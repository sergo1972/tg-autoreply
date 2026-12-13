"""Вход в Telegram на сервере: python -m tg_autoreply.login (запускает tg-autoreply-setup).

Спрашивает номер, код из приложения Telegram и пароль двухэтапной проверки, если он есть.
Сессия сохраняется в STATE_DIR/telegram.session и никуда больше не уходит.
В «Устройствах» Telegram она видна как «vps-riga (автоответы)»: там же её можно закрыть.
"""
from __future__ import annotations

import asyncio
import getpass
import os
import sys

from telethon import TelegramClient

from .creds import secret


async def main() -> int:
    state_dir = os.environ.get("STATE_DIR", "/var/lib/tg-autoreply")
    client = TelegramClient(os.path.join(state_dir, "telegram"), int(secret("api_id")),
                            secret("api_hash"),
                            device_model=os.environ.get("DEVICE_MODEL", "vps-riga (автоответы)"),
                            system_version="Linux", app_version="tg-autoreply 1.0",
                            lang_code="ru", system_lang_code="ru")
    await client.start(
        phone=lambda: input("Номер телефона Telegram (как +84… или +7…): ").strip(),
        code_callback=lambda: input("Код, который пришёл в приложение Telegram: ").strip(),
        password=lambda: getpass.getpass("Пароль двухэтапной проверки (ввод скрыт): "),
    )
    me = await client.get_me()
    print(f"Готово: вход выполнен как {me.first_name}" + (f" (@{me.username})" if me.username else ""))
    await client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
