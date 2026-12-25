"""Запуск сервиса: python -m tg_autoreply (systemd: tg-autoreply.service).

Telethon слушает личку Сергея, aiohttp принимает ответы Claude на 127.0.0.1
(наружу их отдаёт Caddy по HTTPS), бот @KIllerScamerRubot пишет Сергею строки
и принимает его команды. Секреты systemd подкладывает из /etc/credstore
(LoadCredential=), настройки — из /etc/tg-autoreply/config.env.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

import aiohttp
from aiohttp import web
from telethon import TelegramClient, errors, events, functions, types

from .agent import ApiAgent
from .creds import secret
from .core import Config, Core, FireResult, HistItem, InMsg, MARKER, Peer, TgSendError, commands_in, short, to_html
from .store import Store

log = logging.getLogger("tg-autoreply")
EXIT_NO_LOGIN = 3  # systemd не перезапускает с этим кодом: нужен вход в Telegram


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None or v == "":
        raise SystemExit(f"Не задано {name}: проверь /etc/tg-autoreply/config.env")
    return v


def describe(msg) -> str | None:
    """Текст сообщения для Claude; None — стикер или служебное, Claude не будим."""
    if getattr(msg, "action", None):
        return None
    text = msg.raw_text or ""
    kinds = []
    if msg.sticker:
        if not text:
            return None
        kinds.append("стикер")
    elif msg.photo:
        kinds.append("фото")
    elif msg.gif:
        kinds.append("гифка")
    elif msg.video_note:
        kinds.append("видеокружок")
    elif msg.video:
        kinds.append("видео")
    elif msg.voice:
        kinds.append("голосовое, прослушать не могу")
    elif msg.audio:
        kinds.append("аудио")
    elif msg.contact:
        c = msg.contact
        kinds.append("контакт: " + " ".join(x for x in (c.first_name, c.last_name) if x))
    elif msg.geo or msg.venue:
        kinds.append("геолокация")
    elif msg.poll:
        q = msg.poll.poll.question
        kinds.append(f"опрос «{getattr(q, 'text', q)}»")
    elif msg.document:
        name = msg.file.name if msg.file else None
        kinds.append(f"файл «{name or 'без имени'}»")
    if not text and not kinds:
        return None
    if msg.fwd_from:
        kinds.append("переслано из другого чата")
    if msg.via_bot_id:
        kinds.append("через бота")
    links = []
    for e in msg.entities or []:
        if isinstance(e, types.MessageEntityTextUrl):
            links.append(e.url)
    markup = msg.reply_markup
    for row in getattr(markup, "rows", None) or []:
        for b in getattr(row, "buttons", None) or []:
            # Старые слои: KeyboardButtonUrl.url; слой 2026: KeyboardInlineButton.type.url
            url = getattr(b, "url", None) or getattr(getattr(b, "type", None), "url", None)
            if url:
                links.append(url)
    out = "\n".join(x for x in ((f"[{', '.join(kinds)}]" if kinds else ""), text) if x)
    if links:
        out += "\nСкрытые ссылки и кнопки: " + " ".join(links[:10])
    return out


def peer_of(user) -> Peer:
    username = getattr(user, "username", None)
    if not username and getattr(user, "usernames", None):
        username = user.usernames[0].username
    return Peer(
        id=user.id,
        first_name=getattr(user, "first_name", "") or "",
        last_name=getattr(user, "last_name", "") or "",
        username=username,
        is_bot=bool(getattr(user, "bot", False)),
        is_contact=bool(getattr(user, "contact", False)),
        premium=bool(getattr(user, "premium", False)),
        tg_scam=bool(getattr(user, "scam", False) or getattr(user, "fake", False)),
    )


class TelethonTg:
    def __init__(self, client: TelegramClient):
        self.client = client

    async def send(self, chat: int, text: str) -> int:
        try:
            m = await self.client.send_message(chat, text, link_preview=False, parse_mode=None)
            return m.id
        except errors.FloodWaitError as e:
            raise TgSendError("FloodWaitError", f"{e.seconds}s")
        except errors.RPCError as e:
            raise TgSendError(type(e).__name__, str(e)[:200])

    async def history(self, chat: int, limit: int) -> list[HistItem]:
        items = []
        for m in await self.client.get_messages(chat, limit=limit):
            if isinstance(m, types.MessageService):
                continue
            body = describe(m) or "[стикер или служебное]"
            items.append(HistItem(m.id, int(m.date.timestamp()), bool(m.out), body,
                                  auto=bool(getattr(m, "offline", False))))
        return items

    async def find(self, username: str) -> Peer | None:
        """Человек или бот по @имени; None — имени нет или это группа/канал."""
        try:
            user = await self.client.get_entity(username)
        except errors.FloodWaitError as e:
            raise TgSendError("FloodWaitError", f"{e.seconds}s")
        except (ValueError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError):
            return None
        except errors.RPCError as e:
            raise TgSendError(type(e).__name__, str(e)[:200])
        return peer_of(user) if isinstance(user, types.User) else None

    async def set_offline(self) -> None:
        await self.client(functions.account.UpdateStatusRequest(offline=True))


class Bot:
    """Бот @KIllerScamerRubot через Bot API: строки Сергею и его команды."""

    def __init__(self, session: aiohttp.ClientSession, token: str, owner_id: int):
        self.session = session
        self.token = token
        self.owner_id = owner_id
        self.username = None

    async def call(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        try:
            async with self.session.post(url, json=params or {}, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                return await r.json(content_type=None)
        except Exception as e:  # в адресе токен: в лог только тип ошибки
            return {"ok": False, "description": "сеть: " + type(e).__name__}

    async def send_owner(self, text: str, buttons: list[tuple[str, str]] | None = None) -> bool:
        text = short(text, 3800)
        msg = {"chat_id": self.owner_id, "text": to_html(text), "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": True}}
        cmds = commands_in(text)
        if buttons:
            msg["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        elif cmds:
            # Кнопка copy_text (Bot API 7.11): нажал — команда в буфере. У /again с пробелом в конце,
            # чтобы сразу дописать, что сказать.
            msg["reply_markup"] = {"inline_keyboard": [[{
                "text": "Скопировать " + c,
                "copy_text": {"text": c + (" " if c.startswith("/again") else "")},
            }] for c in cmds]}
        r = await self.call("sendMessage", msg)
        if not r.get("ok") and cmds and not buttons:
            log.warning("bot send with buttons failed: %s", r.get("description"))
            msg.pop("reply_markup")
            r = await self.call("sendMessage", msg)
        if not r.get("ok"):
            log.warning("bot send failed: %s", r.get("description"))
        return bool(r.get("ok"))

    async def poll(self, core: Core) -> None:
        offset = 0
        while True:
            r = await self.call("getUpdates", {"offset": offset, "timeout": 50,
                                                "allowed_updates": ["message", "callback_query"]}, timeout=70)
            if not r.get("ok"):
                log.warning("bot getUpdates failed: %s", r.get("description"))
                await asyncio.sleep(15)
                continue
            for u in r.get("result", []):
                offset = max(offset, u["update_id"] + 1)
                cq = u.get("callback_query")
                if cq:
                    try:
                        answer = await core.on_bot_callback((cq.get("from") or {}).get("id"), cq.get("data") or "")
                    except Exception:
                        log.exception("bot callback failed")
                        answer = "Ошибка, смотри журнал сервиса."
                    await self.call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                    m = cq.get("message") or {}
                    if answer and m.get("message_id"):
                        # убрать кнопки, чтобы черновик не отправить дважды
                        await self.call("editMessageReplyMarkup", {"chat_id": self.owner_id,
                                                                    "message_id": m["message_id"]})
                    if answer:
                        await self.send_owner(answer)
                    continue
                m = u.get("message") or {}
                frm = (m.get("from") or {}).get("id")
                chat = (m.get("chat") or {})
                if chat.get("type") != "private" or not frm:
                    continue
                try:
                    answer = await core.on_bot_command(frm, m.get("text") or "", m.get("date"))
                except Exception:
                    log.exception("bot command failed")
                    answer = "Ошибка при выполнении команды, смотри журнал сервиса."
                if answer:
                    await self.send_owner(answer)


class Firer:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str):
        self.session = session
        self.url = url
        self.token = token

    async def __call__(self, text: str) -> FireResult:
        if not self.url or not self.token:
            return FireResult(False, "не заданы адрес или токен задачи")
        headers = {"Authorization": "Bearer " + self.token, "anthropic-version": "2023-06-01",
                   "Content-Type": "application/json"}
        try:
            async with self.session.post(self.url, json={"text": text[:65000]}, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status == 200:
                    return FireResult(True, "ok", 200)
                detail = ""
                try:
                    detail = ((await r.json(content_type=None)).get("error") or {}).get("message", "")
                except Exception:
                    pass
                ra = int(r.headers.get("Retry-After", "0") or 0) if r.headers.get("Retry-After", "").isdigit() else 0
                return FireResult(False, f"код {r.status}" + (f" ({short(detail, 120)})" if detail else ""),
                                  r.status, ra)
        except Exception as e:
            return FireResult(False, "сеть: " + type(e).__name__)


def make_agent(fallback: Firer) -> ApiAgent | None:
    """Claude через API; None — нет ключа или инструкций, работаем через задачу Claude Code."""
    key = secret("anthropic_key", required=False)
    instructions = secret("agent_prompt", required=False)
    if not key or not instructions:
        if key or instructions:
            log.warning("Claude API выключен: нет " + ("инструкций (agent_prompt)" if key else "ключа (anthropic_key)"))
        return None
    from anthropic import AsyncAnthropic
    return ApiAgent(AsyncAnthropic(api_key=key, timeout=120.0), instructions, fallback,
                    model=os.environ.get("CLAUDE_MODEL") or "claude-sonnet-5-6",
                    effort=os.environ.get("CLAUDE_EFFORT") or "medium",
                    max_per_hour=int(os.environ.get("MAX_API_RUNS_PER_HOUR", "20")),
                    max_per_day=int(os.environ.get("MAX_API_RUNS_PER_DAY", "100")))


async def json_body(request: web.Request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def make_app(core: Core, client: TelegramClient) -> web.Application:
    app = web.Application(client_max_size=64 * 1024)

    async def reply(request):
        b = await json_body(request)
        status, data = await core.api_reply(b.get("token"), b.get("text"))
        return web.json_response(data, status=status)

    async def notify(request):
        b = await json_body(request)
        status, data = await core.api_notify(b.get("token"), b.get("text"))
        return web.json_response(data, status=status)

    async def flag(request):
        b = await json_body(request)
        status, data = await core.api_flag(b.get("token"), b.get("reason"))
        return web.json_response(data, status=status)

    async def health(request):
        return web.json_response({
            "ok": True,
            "telegram": "connected" if client.is_connected() else "disconnected",
            "paused": bool(core.store.get("paused")),
            "pending": core.store.pending_count(),
        })

    app.router.add_post("/reply", reply)
    app.router.add_post("/notify", notify)
    app.router.add_post("/flag", flag)
    app.router.add_get("/health", health)
    return app


async def periodic(core: Core) -> None:
    while True:
        await asyncio.sleep(300)
        try:
            core.store.purge()
            await core.retry_pending()
        except Exception:
            log.exception("periodic failed")


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    state_dir = os.environ.get("STATE_DIR", "/var/lib/tg-autoreply")
    api_id = int(secret("api_id"))
    api_hash = secret("api_hash")
    bot_token = secret("bot_token")
    token_key = secret("token_key")
    fire_url = os.environ.get("FIRE_URL", "")
    fire_token = secret("fire_token", required=False)
    listen = os.environ.get("LISTEN", "127.0.0.1:8787")
    host, port = listen.rsplit(":", 1)

    cfg = Config(
        public_url=env("PUBLIC_URL"),
        debounce=float(os.environ.get("DEBOUNCE_SEC", "20")),
        max_wait=float(os.environ.get("MAX_WAIT_SEC", "60")),
        history_limit=int(os.environ.get("HISTORY_LIMIT", "12")),
        reply_to_contacts=os.environ.get("REPLY_TO_CONTACTS", "0") == "1",
        max_replies_per_chat_day=int(os.environ.get("MAX_REPLIES_PER_CHAT_DAY", "20")),
        max_replies_per_hour=int(os.environ.get("MAX_REPLIES_PER_HOUR", "100")),
        takeover_hours=float(os.environ.get("TAKEOVER_HOURS", "1")),
        token_key=token_key,
        fire_configured=bool(fire_url and fire_token),
    )
    session = aiohttp.ClientSession()
    firer = Firer(session, fire_url, fire_token)
    agent = make_agent(firer)
    if agent:
        cfg.fire_configured = True
        cfg.api_model = agent.model

    client = TelegramClient(os.path.join(state_dir, "telegram"), api_id, api_hash,
                            device_model=os.environ.get("DEVICE_MODEL", "vps-riga (автоответы)"),
                            system_version="Linux", app_version="tg-autoreply 1.0",
                            lang_code="ru", system_lang_code="ru")
    store = Store(os.path.join(state_dir, "state.db"))
    await client.connect()
    if not await client.is_user_authorized():
        log.error("Нет входа в Telegram: запусти tg-autoreply-setup login")
        owner = store.get("owner_id")
        if owner:  # Сергей уже входил раньше: бот знает, кому написать
            await Bot(session, bot_token, int(owner)).send_owner(
                "Автоответы остановлены: на сервере нет входа в Telegram (сессию закрыли). "
                "Чтобы включить снова, зайди на сервер и запусти tg-autoreply-setup login")
        await session.close()
        return EXIT_NO_LOGIN
    me = await client.get_me()
    store.put("owner_id", me.id)
    first_start = not store.get("initialized")
    # Первый запуск — на паузе: автоответы включает сам Сергей командой /resume в боте.
    if os.environ.get("START_PAUSED", "1") == "1" and not store.get("initialized"):
        store.put("paused", 1)
    store.put("initialized", 1)
    bot = Bot(session, bot_token, me.id)
    core = Core(cfg, store, TelethonTg(client), bot, agent or firer, owner_id=me.id)
    if agent:
        agent.core = core

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def on_new(event):
        await handle_in(event, edited=False)

    @client.on(events.MessageEdited(incoming=True, func=lambda e: e.is_private))
    async def on_edit(event):
        await handle_in(event, edited=True)

    async def handle_in(event, edited: bool):
        try:
            sender = await event.get_sender()
            if sender is None or not isinstance(sender, types.User):
                return
            await core.on_incoming(InMsg(event.chat_id, event.message.id, int(event.message.date.timestamp()),
                                         peer_of(sender), describe(event.message), edited))
        except Exception:
            log.exception("incoming failed")

    @client.on(events.NewMessage(outgoing=True, func=lambda e: e.is_private))
    async def on_out(event):
        try:
            await core.on_outgoing(event.chat_id, event.message.id, event.message.raw_text or "")
        except Exception:
            log.exception("outgoing failed")

    runner = web.AppRunner(make_app(core, client), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, int(port)).start()

    me_bot = await bot.call("getMe")
    bot.username = (me_bot.get("result") or {}).get("username")
    await bot.call("deleteWebhook", {"drop_pending_updates": False})
    await bot.call("setMyCommands", {"commands": [
        {"command": "status", "description": "Состояние автоответов; /status @имя — скам или нет"},
        {"command": "pause", "description": "Пауза: Claude не отвечает"},
        {"command": "resume", "description": "Снять паузу"},
        {"command": "test", "description": "Проверить связь с Claude"},
        {"command": "again", "description": "Дописать ответ: /again <чат> что дописать"},
    ]})
    try:
        await client(functions.account.UpdateStatusRequest(offline=True))
    except Exception:
        pass

    hello = (f"Автоответы запущены на сервере. Вход в Telegram: {me.first_name}"
             + (f" (@{me.username})" if me.username else "") + ".\n" + core.status_text())
    if store.get("paused"):
        hello += ("\n\nПроверь связь с Claude: /test. Когда придёт «Связь есть», "
                  "включи автоответы: /resume.")
    # После перезапуска (обновление, сбой) не пишем: об обновлении сообщает tg-autoreply-update.
    if first_start and not await bot.send_owner(hello) and bot.username:
        # Бот не может написать первым: отправляем ему /start от имени Сергея и пробуем снова.
        await client.send_message(bot.username, "/start")
        await asyncio.sleep(3)
        await bot.send_owner(hello)

    tasks = [asyncio.create_task(bot.poll(core)), asyncio.create_task(periodic(core))]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    disconnected = asyncio.create_task(client.run_until_disconnected())
    await asyncio.wait([disconnected, asyncio.create_task(stop.wait())], return_when=asyncio.FIRST_COMPLETED)

    code = 0
    if disconnected.done():
        exc = disconnected.exception()
        log.error("Telegram отключился: %r", exc)
        if isinstance(exc, (errors.AuthKeyUnregisteredError, errors.SessionRevokedError,
                            errors.UserDeactivatedError, errors.AuthKeyDuplicatedError)):
            await bot.send_owner("Сессия Telegram на сервере закрыта. Автоответы остановлены. "
                                 "Чтобы включить снова, войди заново: tg-autoreply-setup login")
            code = EXIT_NO_LOGIN
        else:
            code = 1
    for t in tasks:
        t.cancel()
    if agent:
        await agent.drain()
        await agent.client.close()
    await runner.cleanup()
    await client.disconnect()
    await session.close()
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
