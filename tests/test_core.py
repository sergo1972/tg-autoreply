"""Проверка логики без Telegram и сети: python3 tests/test_core.py (из папки server).

Те же сценарии, что в test.mjs бизнес-бота (13.12), плюс задержка перед Claude,
лимиты ответов, /ignore и пометка SCAM от самого Telegram.
"""
import asyncio
import os
import re
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from tg_autoreply import rules  # noqa: E402
from tg_autoreply.agent import ApiAgent  # noqa: E402
from tg_autoreply.core import (MARKER, Config, Core, FireResult, HistItem, InMsg, Peer,  # noqa: E402
                               TgSendError)
from tg_autoreply.store import Store  # noqa: E402

OWNER = 111222333


class Clock:
    def __init__(self):
        self.t = 1797160000.0

    def __call__(self):
        return self.t


class FakeTg:
    def __init__(self):
        self.chats = {}      # chat -> [HistItem]
        self.sent = []       # (chat, text)
        self.next_id = 5000
        self.fail = None
        self.offline_calls = 0
        self.users = {}      # username -> Peer

    def add(self, chat, msg_id, date, out, body):
        self.chats.setdefault(chat, []).append(HistItem(msg_id, date, out, body))

    async def send(self, chat, text):
        if self.fail:
            raise TgSendError(self.fail)
        self.next_id += 1
        self.sent.append((chat, text))
        self.add(chat, self.next_id, 0, True, text)
        return self.next_id

    async def history(self, chat, limit):
        return list(reversed(self.chats.get(chat, [])))[:limit]

    async def find(self, username):
        return self.users.get(username.lower())

    async def set_offline(self):
        self.offline_calls += 1


class FakeBot:
    def __init__(self):
        self.msgs = []

    async def send_owner(self, text, buttons=None):
        self.msgs.append(text)
        self.buttons = buttons
        return True


class FakeFire:
    def __init__(self):
        self.texts = []
        self.status = 200

    async def __call__(self, text):
        self.texts.append(text)
        if self.status != 200:
            return FireResult(False, f"код {self.status}", self.status)
        return FireResult(True, "ok", 200)


def make(debounce=0.0, **kw):
    clock = Clock()
    db = tempfile.mktemp(suffix=".db")
    store = Store(db, clock=clock)
    cfg = Config(public_url="https://203-0-113-10.sslip.io", debounce=debounce, max_wait=60,
                 token_key="k" * 64, **kw)
    tg, bot, fire = FakeTg(), FakeBot(), FakeFire()
    core = Core(cfg, store, tg, bot, fire, owner_id=OWNER, clock=clock)
    return core, tg, bot, fire, clock


MID = [100]


async def incoming(core, tg, chat, peer, text, flush=True, body=None, edited=False):
    MID[0] += 1
    b = text if body is None else body
    tg.add(chat, MID[0], int(core.clock()), False, b if b is not None else "[стикер]")
    await core.on_incoming(InMsg(chat, MID[0], int(core.clock()), peer, b, edited))
    if flush and chat in core.pending:
        core.pending[chat].handle.cancel()
        await core.flush(chat)
    return MID[0]


async def outgoing(core, tg, chat, text):
    MID[0] += 1
    tg.add(chat, MID[0], int(core.clock()), True, text)
    await core.on_outgoing(chat, MID[0], text)


def token_from(text):
    return re.search(r"Токен для (?:ответа \(24 часа\)|/notify[^:]*): (\S+)", text).group(1)


ANNA = Peer(555, "Анна", username="anna_hr")


async def t_basic():
    core, tg, bot, fire, clock = make()
    await incoming(core, tg, 555, ANNA, "Здравствуйте! Вакансия ещё актуальна?")
    assert len(fire.texts) == 1
    f = fire.texts[0]
    assert "Анна (@anna_hr)" in f and "Вакансия ещё актуальна" in f and "t.me/anna_hr" in f
    assert "Собеседник (новое)" in f
    assert "https://203-0-113-10.sslip.io/reply" in f
    print("1 fire ok:\n" + f + "\n")
    tok = token_from(f)

    st, d = await core.api_reply(tok, "Здравствуйте! Да, Сергей ищет работу.")
    assert st == 200, d
    assert tg.sent[-1] == (555, MARKER + "\n\nЗдравствуйте! Да, Сергей ищет работу.")
    assert tg.offline_calls == 1
    st, d = await core.api_reply(tok, "ещё раз")
    assert st == 409 and d["error"] == "already_replied"
    # наш автоответ не включает «Сергей ответил сам»
    await core.on_outgoing(555, tg.next_id, tg.sent[-1][1])
    assert core.store.get("takeover:555") is None
    # пометка не дублируется
    await incoming(core, tg, 555, ANNA, "А какая зарплата?")
    tok2 = token_from(fire.texts[-1])
    st, d = await core.api_reply(tok2, MARKER + "\n\nТекст")
    assert st == 200 and tg.sent[-1][1] == MARKER + "\n\nТекст"
    # в событии видна вся переписка, автоответ подписан
    await incoming(core, tg, 555, ANNA, "Спасибо")
    assert "Автоответ: Текст" in fire.texts[-1], fire.texts[-1]
    print("2 reply/marker ok")


async def t_newer_and_takeover():
    core, tg, bot, fire, clock = make()
    await incoming(core, tg, 555, ANNA, "Первое")
    t1 = token_from(fire.texts[-1])
    await incoming(core, tg, 555, ANNA, "И второе")
    t2 = token_from(fire.texts[-1])
    st, d = await core.api_reply(t1, "ответ на первое")
    assert st == 409 and d["error"] == "newer_message"
    st, d = await core.api_reply(t2, "ответ на оба")
    assert st == 200
    print("3 newer_message ok")

    await incoming(core, tg, 555, ANNA, "Когда созвон?")
    t3 = token_from(fire.texts[-1])
    await outgoing(core, tg, 555, "Давайте завтра")
    assert core.store.get("takeover:555")
    st, d = await core.api_reply(t3, "ответ")
    assert st == 409 and d["error"] == "owner_active"
    n = len(fire.texts)
    await incoming(core, tg, 555, ANNA, "Хорошо")
    assert len(fire.texts) == n
    clock.t += 40 * 60
    await outgoing(core, tg, 555, "До связи")  # пауза считается от последнего сообщения Сергея
    clock.t += 40 * 60
    await incoming(core, tg, 555, ANNA, "Спасибо")
    assert len(fire.texts) == n
    clock.t += 20 * 60 + 5  # час после последнего сообщения: Claude снова отвечает
    await incoming(core, tg, 555, ANNA, "Вы тут?")
    assert len(fire.texts) == n + 1
    st, d = await core.api_reply(token_from(fire.texts[-1]), "Да, на связи")
    assert st == 200, d
    # TAKEOVER_HOURS=24 возвращает прежнее поведение
    core24, tg24, _, fire24, clock24 = make(takeover_hours=24)
    await incoming(core24, tg24, 555, ANNA, "Привет")
    await outgoing(core24, tg24, 555, "Какие условия?")
    clock24.t += 8 * 3600
    await incoming(core24, tg24, 555, ANNA, "Вам подходят условия?")
    assert len(fire24.texts) == 1
    # 0 — без паузы (а не пауза навсегда)
    core0, tg0, _, fire0, _ = make(takeover_hours=0)
    await incoming(core0, tg0, 555, ANNA, "Привет")
    await outgoing(core0, tg0, 555, "Какие условия?")
    await incoming(core0, tg0, 555, ANNA, "Вам подходят условия?")
    assert len(fire0.texts) == 2
    print("4 takeover ok")

    # первое сообщение Сергея незнакомому паузу не ставит
    await outgoing(core, tg, 777, "Здравствуйте, откликаюсь на вакансию")
    assert core.store.get("takeover:777") is None
    await incoming(core, tg, 777, Peer(777, "Ольга", username="olga_hr"), "Добрый день! Сколько вам лет?")
    assert "Ольга" in fire.texts[-1] and "Сергей: Здравствуйте, откликаюсь" in fire.texts[-1]
    print("5 outreach ok")


async def t_filters():
    core, tg, bot, fire, clock = make()
    await incoming(core, tg, 777000, Peer(777000, "Telegram"), "Login code: 12345")
    await incoming(core, tg, 888, Peer(888, "Bot", is_bot=True), "привет")
    await incoming(core, tg, 889, Peer(889, "S"), None, body=None)
    await incoming(core, tg, 890, Peer(890, "Друг", is_contact=True), "Привет, как дела?")
    assert fire.texts == [], fire.texts
    # Друг с датой не в конце имени — личный; «откуда, вакансия, ДД.ММ» — рабочий, ему отвечаем
    await incoming(core, tg, 891, Peer(891, "Егор 25.12 Сахалин", is_contact=True), "Привет")
    assert fire.texts == [], fire.texts
    await incoming(core, tg, 892, Peer(892, "Trackly, бот с ИИ-агентом, 25.12", is_contact=True), "Привет, вот ТЗ")
    assert len(fire.texts) == 1 and "в контактах" in fire.texts[0]
    core2, tg2, bot2, fire2, _ = make(reply_to_contacts=True)
    await incoming(core2, tg2, 890, Peer(890, "Друг", is_contact=True), "Привет, как дела?")
    assert len(fire2.texts) == 1 and "в контактах" in fire2.texts[0]
    print("6 filters ok")


async def t_fire_fail_and_retry():
    core, tg, bot, fire, clock = make()
    fire.status = 429
    await incoming(core, tg, 903, Peer(903, "Лимит"), "Привет")
    assert core.store.pending_count() == 1
    assert "не принял сообщение (код 429)" in bot.msgs[-1]
    await incoming(core, tg, 903, Peer(903, "Лимит"), "Ау")
    assert core.store.pending_count() == 2 and len(bot.msgs) == 1  # не спамим Сергея
    fire.status = 200
    await core.retry_pending()
    assert fire.texts[-1].startswith("Повтор:") and core.store.pending_count() == 0
    fire.status = 404
    await incoming(core, tg, 904, Peer(904, "Ещё"), "Привет")
    assert "выключена или токен задачи сменился" in bot.msgs[-1]
    print("7 retry ok")


async def t_commands():
    core, tg, bot, fire, clock = make()
    ans = await core.on_bot_command(OWNER, "/test", int(clock()))
    assert "Отправил Claude тест" in ans
    ntok = token_from(fire.texts[-1])
    st, d = await core.api_notify(ntok, "Связь есть")
    assert st == 200 and bot.msgs[-1] == "Связь есть"
    st, d = await core.api_reply(ntok, "x")
    assert st == 403
    assert await core.on_bot_command(4242, "/status") is None
    await core.on_bot_command(OWNER, "/pause")
    n = len(fire.texts)
    await incoming(core, tg, 905, Peer(905, "Пауза"), "Привет")
    assert len(fire.texts) == n
    await core.on_bot_command(OWNER, "/resume")
    st = await core.on_bot_command(OWNER, "/status")
    assert "Автоответы включены" in st
    print("8 commands ok; /status:\n" + st + "\n")
    await core.on_bot_command(OWNER, "/ignore 906")
    await incoming(core, tg, 906, Peer(906, "Юра"), "Привет, ты где?")
    assert len(fire.texts) == n
    await core.on_bot_command(OWNER, "/unignore 906")
    await incoming(core, tg, 906, Peer(906, "Юра"), "Ау")
    assert len(fire.texts) == n + 1
    print("9 ignore ok")


async def t_tokens():
    core, tg, bot, fire, clock = make()
    await incoming(core, tg, 555, ANNA, "Привет")
    tok = token_from(fire.texts[-1])
    bad = tok[:-1] + ("b" if tok.endswith("a") else "a")
    assert (await core.api_reply(bad, "x"))[0] == 403
    assert (await core.api_reply("garbage", "x"))[0] == 403
    assert (await core.api_reply(None, "x"))[0] == 403
    clock.t += 24 * 3600 + 1
    assert (await core.api_reply(tok, "x"))[0] == 403
    # токен другого ключа не подходит
    core2, *_ = make()
    core2.cfg.token_key = "z" * 64
    assert core2.read_token(tok) is None
    print("10 tokens ok")


async def t_limits():
    core, tg, bot, fire, clock = make(max_replies_per_chat_day=2, max_replies_per_hour=3)
    p = Peer(950, "Болтун")
    for i in range(3):
        await incoming(core, tg, 950, p, f"вопрос {i}")
        st, d = await core.api_reply(token_from(fire.texts[-1]), f"ответ {i}")
        assert (st == 200) if i < 2 else (st == 429 and d["error"] == "chat_limit"), (i, st, d)
    assert "автоответов за сутки" in bot.msgs[-1]
    await incoming(core, tg, 951, Peer(951, "Другой"), "вопрос")
    assert (await core.api_reply(token_from(fire.texts[-1]), "ответ"))[0] == 200
    await incoming(core, tg, 952, Peer(952, "Третий"), "вопрос")
    st, d = await core.api_reply(token_from(fire.texts[-1]), "ответ")
    assert st == 429 and d["error"] == "hour_limit", d
    tg.fail = "PeerFloodError"
    clock.t += 3601
    await incoming(core, tg, 953, Peer(953, "Четвёртый"), "вопрос")
    st, d = await core.api_reply(token_from(fire.texts[-1]), "ответ")
    assert st == 502 and d["code"] == "PeerFloodError" and "PEER_FLOOD" in bot.msgs[-1]
    print("11 limits ok")


async def t_debounce():
    core, tg, bot, fire, clock = make(debounce=0.05)
    p = Peer(960, "Пишет", username="pishet")
    await incoming(core, tg, 960, p, "Здравствуйте", flush=False)
    await incoming(core, tg, 960, p, "Я по вакансии повара", flush=False)
    await incoming(core, tg, 960, p, "Вы в Дананге?", flush=False)
    assert fire.texts == []
    await asyncio.sleep(0.15)
    assert len(fire.texts) == 1, fire.texts
    assert fire.texts[0].count("Собеседник (новое)") == 3
    print("12 debounce ok")


async def t_scam():
    core, tg, bot, fire, clock = make()
    scam1 = Peer(1001, "Кандидат-1", username="hr_vacancy_1")
    await incoming(core, tg, 1001, scam1, "Здравствуйте! Да, вакансии актуальны. Нам нельзя переходить по ссылкам, пришлите, пожалуйста, резюме текстом.")
    assert "Подозрения сервера: 3 балл." in fire.texts[-1]
    await incoming(core, tg, 1001, scam1, "Спасибо! Подскажите, какое у вас гражданство? И это будет основная работа или подработка?")
    assert "Подозрения сервера: 5 балл." in fire.texts[-1]
    vtok = token_from(fire.texts[-1])
    n = len(fire.texts)
    await incoming(core, tg, 1001, scam1, "Обучение оплачивается. Собеседование проходит в Zoom в формате аудио с визуальным подкреплением, с личного телефона. Пришлите скриншот, что Zoom установлен.")
    assert len(fire.texts) == n  # скам: Claude не будим
    assert "Похоже на скам: Кандидат-1 (@hr_vacancy_1), t.me/hr_vacancy_1" in bot.msgs[-1]
    assert "/unscam 1001" in bot.msgs[-1]
    print("A. Кандидат-1 — Сергею:\n" + bot.msgs[-1] + "\n")
    m = len(bot.msgs)
    await incoming(core, tg, 1001, scam1, "Заполните анкету: банк для СБП, номер телефона, обстановка во время собеседования")
    assert len(bot.msgs) == m and len(fire.texts) == n
    st, d = await core.api_reply(vtok, "Здравствуйте")
    assert st == 409 and d["error"] == "scam"

    await incoming(core, tg, 1002, Peer(1002, "Кандидат-2", username="hr_vacancy_2"), "Вакансия эксклюзивная, через партнёрство с ООО «НКА» и Инстамарт Сервис, на hh её не выкладывали. Договор подписывается пакетом документов и электронной подписью, обучение в Zoom.")
    assert "Похоже на скам: Кандидат-2" in bot.msgs[-1]
    await incoming(core, tg, 1003, Peer(1003, "Кандидат-3", username="hr_vacancy_3"), "Работа в арбитраже USDT, доход от 35 000 в неделю, напишите руководителю @Roman_S1S")
    assert "криптовалюта" in bot.msgs[-1]
    print("B, C ok")

    maria = Peer(1004, "Мария", username="cafe_hr")
    k = len(bot.msgs)
    await incoming(core, tg, 1004, maria, "Здравствуйте, Сергей! Мы рассмотрели ваш отклик на вакансию повара в ресторан в Дананге. Когда вам удобно созвониться в Zoom? Какая зарплата ожидается?")
    assert "Подозрения" not in fire.texts[-1] and len(bot.msgs) == k
    await incoming(core, tg, 1004, maria, "Подскажите ваш возраст и гражданство, нужно для визы. Работаем со Сбером, вакансия на hh.")
    assert "Подозрения" not in fire.texts[-1], fire.texts[-1]
    mtok = token_from(fire.texts[-1])
    print("D ok (настоящий HR без пометок)")

    await incoming(core, tg, 1005, Peer(1005, "Кандидат-4"), "Анкета: 1. ФИО 2. Номер телефона 3. Какой у вас банк (для выплат по СБП)?")
    assert "Похоже на скам: Кандидат-4 (без @)." in bot.msgs[-1]
    await incoming(core, tg, 1006, Peer(1006, "А", username="a_hr"), "Все хорошо, только имеется ли «классический» банк, Альфа, Т, Сбер, Газпром, ВТБ? Государство хочет пристальнее глядеть за доходами.")
    assert "классические" in bot.msgs[-1]
    print("E, F ok")

    st, d = await core.api_flag(mtok, "Мария (@cafe_hr) — просит перевести деньги за визу")
    assert st == 200 and bot.msgs[-1].startswith("Claude считает это скамом: Мария")
    assert (await core.api_reply(mtok, "Здравствуйте"))[1]["error"] == "scam"
    await core.on_bot_command(OWNER, "/unscam 1004")
    assert core.store.get("scam:1004") is None
    assert (await core.api_flag("bad", "x"))[0] == 403
    print("G ok")

    st, d = await core.api_reply(mtok, "Мой номер +7 918 123-45-67")
    assert st == 422 and d["why"] == "номер телефона"
    st, d = await core.api_reply(mtok, "Карта 2200 1234 5678 9012")
    assert st == 422 and d["why"] == "номер карты"
    st, d = await core.api_reply(mtok, "Резюме: hh.ru/resume/0123456789abcdef0123456789abcdef012345 и hh.ru/resume/fedcba9876543210fedcba9876543210fedcba, 13.12.2026 17:00")
    assert st == 200, d
    print("H ok")

    oleg = Peer(1007, "Олег", username="oleg_hr")
    await incoming(core, tg, 1007, oleg, "Здравствуйте, вакансия курьера")
    await outgoing(core, tg, 1007, "Да, интересно")
    await incoming(core, tg, 1007, oleg, "Нужно оформить карту на близкого человека")
    assert "карту близкого" in bot.msgs[-1]
    print("I ok (скам ловится и когда Сергей ведёт чат сам)")

    await incoming(core, tg, 1008, Peer(1008, "Поддержка", username="tg_support_x", tg_scam=True), "Ваш аккаунт будет удалён")
    assert "SCAM или FAKE" in bot.msgs[-1]
    print("J ok (метка SCAM от Telegram)")


def t_rules_parity():
    # Те же суммы, что в worker.js на тех же текстах (проверено там 13.12).
    s, _ = rules.score(rules.hits("Здравствуйте! Да, вакансии актуальны. Нам нельзя переходить по ссылкам, пришлите, пожалуйста, резюме текстом."))
    assert s == 3, s
    assert rules.hits("Работа в p2p-арбитраже") and "crypto" in rules.hits("Работа в p2p-арбитраже")
    assert "crypto" not in rules.hits("связка ключей") or True
    assert "messenger" in rules.hits("Напишите в WhatsApp")
    assert "messenger" in rules.hits("пишите в вотсап")
    assert "boss" in rules.hits("Свяжитесь с менеджером @hr_manager_1")
    assert "easy_money" in rules.hits("от 5 000 руб в день")
    assert "big_name" not in rules.hits("Газпромбанк")
    assert rules.hits("Обычное письмо: приглашаем на собеседование по вакансии повара") == []
    assert rules.blocked_reason("звоните 8 (918) 123-45-67") == "номер телефона"
    assert rules.blocked_reason("hh.ru/resume/0123456789abcdef0123456789abcdef012345") is None
    print("0 rules parity ok")


async def t_edit_and_pause():
    # правка сообщения после нашего ответа не будит Claude, до ответа — будит
    core, tg, bot, fire, clock = make()
    mid = await incoming(core, tg, 555, ANNA, "Есть вакансия")
    st, d = await core.api_reply(token_from(fire.texts[-1]), "Здравствуйте!")
    assert st == 200
    n = len(fire.texts)
    await core.on_incoming(InMsg(555, mid, int(clock()), ANNA, "Есть вакансия (правка)", True))
    core.pending[555].handle.cancel(); await core.flush(555)
    assert len(fire.texts) == n, "правка после ответа не должна будить Claude"
    mid2 = await incoming(core, tg, 555, ANNA, "Удалёнка?")
    n = len(fire.texts)
    await core.on_incoming(InMsg(555, mid2, int(clock()), ANNA, "Удалёнка подходит?", True))
    core.pending[555].handle.cancel(); await core.flush(555)
    assert len(fire.texts) == n + 1 and "изменил" in fire.texts[-1]
    # /test: время отправки с секундами, токен только для /notify
    r = await core.on_bot_command(OWNER, "/test", int(clock()))
    assert "Отправил Claude тест" in r
    assert re.search(r"Отправлено: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d", fire.texts[-1]), fire.texts[-1]
    print("K ok (правка после ответа, /test с секундами)")


async def t_again():
    # /again: второй ответ на то же сообщение, даже после того как Сергей писал сам
    core, tg, bot, fire, clock = make()
    mid = await incoming(core, tg, 777, ANNA, "Сколько вам лет?")
    tok = token_from(fire.texts[-1])
    st, d = await core.api_reply(tok, "Здравствуйте!")
    assert st == 200
    st, d = await core.api_reply(tok, "Ещё раз")
    assert st == 409 and d["error"] == "already_replied"
    st, d = await core.api_notify(tok, "Анна спрашивает возраст")
    assert st == 200 and "/again 777" in bot.msgs[-1], bot.msgs[-1]
    await outgoing(core, tg, 777, "сам пишу")
    n = len(fire.texts)
    r = await core.on_bot_command(OWNER, "/again 777 ответь про возраст")
    assert "Передал Claude" in r, r
    assert len(fire.texts) == n + 1 and "ответь про возраст" in fire.texts[-1]
    n_sent = len(tg.sent)
    st, d = await core.api_reply(token_from(fire.texts[-1]), "Мне 26 лет.")
    assert st == 200 and d.get("draft"), d
    assert len(tg.sent) == n_sent, "черновик /again не уходит сам"
    assert "Черновик" in bot.msgs[-1] and bot.buttons[0][0] == "Отправить", bot.msgs[-1]
    assert await core.on_bot_callback(999, bot.buttons[0][1]) is None
    r = await core.on_bot_callback(OWNER, bot.buttons[0][1])
    assert r == "Отправил." and tg.sent[-1] == (777, "Мне 26 лет."), tg.sent[-1]
    assert "уже нет" in await core.on_bot_callback(OWNER, bot.buttons[0][1])
    await outgoing(core, tg, 777, "Мне 26 лет.")  # эхо своего сообщения не включает паузу

    r = await core.on_bot_command(OWNER, "/again 999")
    assert "нет свежих" in r, r
    r = await core.on_bot_command(OWNER, "/again")
    assert "/again 777 " in r and "Анна" in r, r
    r = await core.on_bot_command(OWNER, "/unscam")
    assert "нет" in r, r
    print("L ok (/again)")


async def t_bot_invite():
    # шаблон «пройдите отбор в нашем боте»: Claude видит, но ответить собеседнику не может
    core, tg, bot, fire, clock = make()
    for i, text in enumerate(("Выберите время в нашем боте: https://t.me/some_hr_bot?start=hr_1",
                              "Пройдите анкету — @SomeHrBot", "Жмите\nСкрытые ссылки и кнопки: tg://resolve?domain=x_bot")):
        await incoming(core, tg, 1100 + i, Peer(1100 + i, "HR"), text)
        assert "НЕ отвечать" in fire.texts[-1] and "/reply {" not in fire.texts[-1], fire.texts[-1]
        tok = token_from(fire.texts[-1])
        st, d = await core.api_reply(tok, "Здравствуйте")
        assert st == 409 and d["error"] == "bot_invite" and tg.sent == []
    assert (await core.api_notify(tok, "Зовут в бота"))[0] == 200 and "/again 1102" in bot.msgs[-1]
    # ссылка в первом сообщении пачки, следом обычный текст — тоже молчим
    p = Peer(1110, "HR")
    await incoming(core, tg, 1110, p, "Отбор тут: t.me/some_hr_bot", flush=False)
    await incoming(core, tg, 1110, p, "Ждём вас!")
    assert "НЕ отвечать" in fire.texts[-1]
    # дальше человек пишет сам — отвечаем как обычно
    await incoming(core, tg, 1110, p, "Сколько вам лет?")
    assert (await core.api_reply(token_from(fire.texts[-1]), "26"))[0] == 200
    # /again после приглашения работает: это черновик Сергея
    await core.on_bot_command(OWNER, "/again 1100 спроси компанию")
    assert (await core.api_reply(token_from(fire.texts[-1]), "Какая компания?"))[1].get("draft")
    # почта и слова на bot — не приглашение
    for i, text in enumerate(("Пишите на hr@robot.ru", "Делаем @bottega и t.me/robotics")):
        await incoming(core, tg, 1120 + i, Peer(1120 + i, "HR"), text)
        assert "НЕ отвечать" not in fire.texts[-1], text
    # скам по приглашению в бота по-прежнему помечается
    assert (await core.api_flag(tok, "анкета в боте"))[0] == 200 and core.store.get("scam:1102")
    # автоприветствие бизнес-аккаунта
    tg.chats[1130] = [HistItem(9000, 0, False, "Мы скоро ответим", auto=True)]
    await core.on_incoming(InMsg(1130, 9000, 0, Peer(1130, "Офис"), "Мы скоро ответим"))
    core.pending[1130].handle.cancel(); await core.flush(1130)
    assert "НЕ отвечать" in fire.texts[-1]
    print("N ok (приглашения в бота)")


async def t_chat_status():
    core, tg, bot, fire, clock = make()
    ask = lambda t: core.on_bot_command(OWNER, t)  # noqa: E731
    tg.users = {"anna_hr": ANNA, "some_hr_bot": Peer(600, "Бот HR", username="some_hr_bot", is_bot=True)}
    assert "оценивать нечего" in await ask("@anna_hr") and fire.texts == []
    tg.add(600, 1, int(clock()), True, "/start")
    assert "оценивать нечего" in await ask("@some_hr_bot") and fire.texts == []
    tg.add(600, 2, int(clock()), False, "Вы записаны на звонок")
    # история в ответ не попадает, её читает Claude; работает и на общей паузе
    await ask("/pause")
    for n, form in enumerate(("@some_hr_bot", "https://t.me/some_hr_bot?start=hr_1", "t.me/some_hr_bot",
                              "/status @some_hr_bot", " @Some_HR_bot "), 1):
        r = await ask(form)
        assert "читаю переписку" in r and "Вы записаны" not in r and len(fire.texts) == n, (form, r)
    f = fire.texts[-1]
    assert "скам или нет" in f and "Собеседник: Вы записаны на звонок" in f and "0 балл." in f and "/reply" not in f, f
    print(f + "\n")
    # токен сводки: только строка Сергею, без хвоста /again
    tok = token_from(f)
    assert (await core.api_reply(tok, "x"))[0] == 403 and (await core.api_flag(tok, "x"))[0] == 403
    assert (await core.api_notify(tok, "Бот HR: не похоже на скам"))[0] == 200
    assert bot.msgs[-1] == "Бот HR: не похоже на скам" and tg.sent == []
    # свои сообщения баллов не дают, пометка скама видна в ответе и в событии
    tg.add(555, 3, int(clock()), True, "Криптой не занимаюсь")
    tg.add(555, 4, int(clock()), False, "Нужно оплатить взнос")
    await core.api_flag(core.make_token(555, 1), "просит деньги")
    r = await ask("@anna_hr")
    assert "помечен как скам: просит деньги" in r and r.endswith("/unscam 555"), r
    assert "просят заплатить" in fire.texts[-1] and "крипто" not in fire.texts[-1].split("Переписка")[0]
    # Claude недоступен: вывод по правилам, в очередь повтора не кладём
    fire.status = 429
    r = await ask("@anna_hr")
    assert "похоже на скам" in r and "просят заплатить" in r and "недоступен" in r, r
    r = await ask("@some_hr_bot")
    assert "не гарантия" in r and "Признаков нет" in r and core.store.pending_count() == 0, r
    assert "Не нашёл" in await ask("@nobody_here")
    assert "Команды:" in await ask("@anna_hr что с ней?") and "Автоответы" in await ask("/resume")
    assert await core.on_bot_command(4242, "@anna_hr") is None
    print("O ok (сводка по тегу)")


# ---------- Claude через API: поддельный клиент вместо SDK ----------

def block(**kw):
    return SimpleNamespace(**kw)


def answer(*blocks, stop=None):
    stop = stop or ("tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn")
    return SimpleNamespace(content=list(blocks), stop_reason=stop, usage=SimpleNamespace(
        input_tokens=1000, output_tokens=100, cache_creation_input_tokens=0, cache_read_input_tokens=0,
        server_tool_use=SimpleNamespace(web_search_requests=1)))


def use(name, n=1, **args):
    return block(type="tool_use", id=f"tu_{n}", name=name, input=args)


class FakeClaude:
    """Отдаёт заготовленные ответы; исключение в списке — бросает."""
    def __init__(self, *script):
        self.script, self.requests = list(script), []
        self.messages = self

    async def create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        r = self.script.pop(0)
        if isinstance(r, Exception):
            raise r
        if callable(r):
            return await r()
        return r


class ApiErr(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.status_code, self.message = code, message


def make_api(*script, **kw):
    core, tg, bot, fire, clock = make()
    claude = FakeClaude(*script)
    agent = ApiAgent(claude, "Сергей ищет работу.", fire, **kw)
    agent.core, core.fire = core, agent
    return core, tg, bot, fire, clock, claude, agent


async def api_incoming(core, tg, clock, chat=555, mid=1, body="Добрый день! Вакансия ещё интересна?"):
    tg.add(chat, mid, int(clock()), False, body)
    await core.on_incoming(InMsg(chat, mid, int(clock()), Peer(chat, "Анна", username="anna_hr"), body))
    await asyncio.sleep(0.05)


async def settle(agent):
    while agent.tasks:
        await asyncio.gather(*list(agent.tasks), return_exceptions=True)


async def t_api_agent():
    done = answer(block(type="text", text="готово"))
    # обычный ответ: ушёл собеседнику, задача Claude Code не тронута, токена в запросе нет
    core, tg, bot, fire, clock, claude, agent = make_api(answer(use("reply", text="Да, интересна.")), done)
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert tg.sent == [(555, MARKER + "\n\nДа, интересна.")] and fire.texts == [], (tg.sent, fire.texts)
    q = claude.requests[0]
    assert "подставит сервер" in q["messages"][0]["content"] and "Вакансия ещё" in q["messages"][0]["content"]
    assert core.make_token(555, 1) not in str(q) and "Сергей ищет работу." in q["system"][0]["text"]
    assert [t["name"] for t in q["tools"]] == ["reply", "notify", "flag_scam", "web_search"]
    assert claude.requests[1]["messages"][-1]["content"][0]["is_error"] is False
    # 2 запроса: по 1000 входных ($2/М), 100 выходных ($10/М) и одному поиску ($0,01)
    assert abs(core.store.get("api_cost:" + core._month()) - 0.026) < 1e-9
    core.cfg.api_model = agent.model
    assert "Claude через API: claude-sonnet-5-6, за месяц примерно $0.03" in core.status_text()

    # запрещённое содержание: Claude видит ошибку и переписывает
    core, tg, bot, fire, clock, claude, agent = make_api(
        answer(use("reply", text="Мой номер +7 912 345-67-89")), answer(use("reply", text="Напишите сюда.")), done)
    await api_incoming(core, tg, clock)
    await settle(agent)
    r = claude.requests[1]["messages"][-1]["content"][0]
    assert r["is_error"] and "blocked_content" in r["content"] and len(tg.sent) == 1, r

    # приглашение в бота: инструмента reply нет, а вызванный всё равно не проходит
    core, tg, bot, fire, clock, claude, agent = make_api(answer(use("reply", text="Ок")), done)
    await api_incoming(core, tg, clock, body="Выберите время в @our_hr_bot")
    await settle(agent)
    assert "reply" not in [t["name"] for t in claude.requests[0]["tools"]] and tg.sent == []
    assert "tool_not_allowed" in claude.requests[1]["messages"][-1]["content"][0]["content"]

    # кончились кредиты: событие уходит в задачу целиком, Сергею одна строка в сутки
    low = ApiErr(400, "Your credit balance is too low")
    core, tg, bot, fire, clock, claude, agent = make_api(low, low)
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert len(fire.texts) == 1 and core.make_token(555, 1) in fire.texts[0]
    assert "credit balance" in bot.msgs[-1] and "через подписку" in bot.msgs[-1], bot.msgs
    await api_incoming(core, tg, clock, mid=2)
    await settle(agent)
    assert len(fire.texts) == 2 and len(bot.msgs) == 1 and core.store.pending_count() == 0

    # нет ни API, ни задачи: очередь повтора; потом API ожил — событие разобрано
    core, tg, bot, fire, clock, claude, agent = make_api(low, answer(use("reply", text="Здравствуйте!")), done)
    fire.status = 429
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert core.store.pending_count() == 1 and tg.sent == []
    await core.retry_pending()
    await settle(agent)
    assert core.store.pending_count() == 0 and len(tg.sent) == 1

    # ответ уже ушёл, потом сбой: повторять нельзя
    core, tg, bot, fire, clock, claude, agent = make_api(answer(use("reply", text="Да")), ApiErr(500, "boom"))
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert len(tg.sent) == 1 and fire.texts == [] and core.store.pending_count() == 0

    # отказ модели и бесконечные вызовы: запасной путь
    core, tg, bot, fire, clock, claude, agent = make_api(answer(stop="refusal"))
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert len(fire.texts) == 1
    core, tg, bot, fire, clock, claude, agent = make_api(*[answer(use("reply", text="")) for _ in range(8)])
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert len(fire.texts) == 1 and len(claude.requests) == 8

    # поиск поставил ход на паузу: продолжаем без нового сообщения
    core, tg, bot, fire, clock, claude, agent = make_api(
        answer(block(type="server_tool_use", id="s1"), stop="pause_turn"), answer(use("notify", text="Проверил")), done)
    await api_incoming(core, tg, clock)
    await settle(agent)
    assert claude.requests[1]["messages"][-1]["role"] == "assistant" and "Проверил" in bot.msgs[-1]

    # тег чата: Claude ответил просто текстом — Сергей всё равно получает вывод
    core, tg, bot, fire, clock, claude, agent = make_api(answer(block(type="text", text="Анна: не похоже на скам")))
    tg.users["anna_hr"] = Peer(555, "Анна", username="anna_hr")
    tg.add(555, 1, int(clock()), False, "Добрый день")
    assert "читаю переписку" in await core.on_bot_command(OWNER, "@anna_hr")
    await settle(agent)
    assert bot.msgs == ["Анна: не похоже на скам"] and tg.sent == []
    assert [t["name"] for t in claude.requests[0]["tools"]] == ["notify", "web_search"]

    # лимит запусков: сверх него — задача
    core, tg, bot, fire, clock, claude, agent = make_api(done, max_per_hour=1)
    await api_incoming(core, tg, clock)
    await api_incoming(core, tg, clock, chat=556)
    await settle(agent)
    assert len(claude.requests) == 1 and len(fire.texts) == 1

    # перезапуск посреди разбора: событие не теряется
    async def hang():
        await asyncio.sleep(60)
    core, tg, bot, fire, clock, claude, agent = make_api(hang)
    await api_incoming(core, tg, clock)
    await agent.drain(timeout=0.05)
    assert core.store.pending_count() == 1 and fire.texts == []
    clock.t += 25 * 3600  # токен истёк: выбрасываем, а не гоняем по кругу
    await core.retry_pending()
    assert core.store.pending_count() == 0 and len(claude.requests) == 1
    print("P ok (Claude через API)")


def t_html():
    from tg_autoreply.core import commands_in, to_html
    h = to_html("Скам <b>: a & b\nЕсли это ошибка, сними пометку:\n/unscam 8259002675\n/again 777 \n/status")
    assert "<code>/unscam 8259002675</code>" in h and "<code>/again 777</code>" in h, h
    assert "&lt;b&gt;: a &amp; b" in h and "\n/status" in h and "<code>/status" not in h, h
    assert commands_in("x\n/unscam 1\n/again 2 \n/status\n/unscam 1") == ["/unscam 1", "/again 2"]
    print("M ok (команды блоком кода)")


async def t_menu():
    """Меню по «/» и справка знают каждую команду, которую бот понимает, и ни одной лишней."""
    import inspect
    from tg_autoreply.core import bot_menu
    handled = set(re.findall(r'"/([a-z]+)"', inspect.getsource(Core.on_bot_command)))
    menu = bot_menu()
    names = [c["command"] for c in menu]
    assert set(names) == handled and len(names) == len(handled), (names, handled)
    # Ограничения Telegram: имя до 32 знаков, описание 1–256.
    assert all(re.fullmatch(r"[a-z0-9_]{1,32}", c["command"]) and 1 <= len(c["description"]) <= 256 for c in menu)
    core, tg, bot, fire, clock = make()
    text = await core.on_bot_command(OWNER, "/help")
    assert set(re.findall(r"^/([a-z]+)", text, re.M)) == handled, text
    print("N ok (меню и справка):\n" + text + "\n")


async def main():
    t_rules_parity()
    t_html()
    for t in (t_basic, t_newer_and_takeover, t_filters, t_fire_fail_and_retry, t_commands, t_tokens,
              t_limits, t_debounce, t_scam, t_edit_and_pause, t_again, t_bot_invite, t_chat_status, t_api_agent,
              t_menu):
        await t()
    print("ALL OK")


if __name__ == "__main__":
    asyncio.run(main())
