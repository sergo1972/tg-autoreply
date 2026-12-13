"""Секреты сервиса: systemd кладёт их файлами в $CREDENTIALS_DIRECTORY (LoadCredential=)."""
from __future__ import annotations

import os


def secret(name: str, required: bool = True) -> str:
    """Секрет из $CREDENTIALS_DIRECTORY (systemd LoadCredential=, файлы /etc/credstore).

    Для тестов на маке можно задать переменную окружения с тем же именем в верхнем регистре.
    Значение «none» значит «не задан» (так установщик помечает пропущенный токен задачи).
    """
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    v = ""
    if d and os.path.exists(os.path.join(d, name)):
        with open(os.path.join(d, name), encoding="utf-8") as f:
            v = f.read().strip()
    else:
        v = os.environ.get(name.upper(), "").strip()
    if v.lower() == "none":
        v = ""
    if required and not v:
        raise SystemExit(f"Нет секрета {name}: запусти sudo tg-autoreply-setup secrets")
    return v
