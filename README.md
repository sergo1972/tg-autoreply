# Автоответы в личке Telegram (сервер vps-riga)

Незнакомый человек пишет Сергею в личку, сервис на сервере сразу видит сообщение,
отсеивает скам и будит Claude. Claude отвечает от имени Сергея с пометкой
«Автоответ (Сергей не на связи)», а Сергею пишет строки через бота @KIllerScamerRubot.
Мак для этого не нужен.

## Как идёт сообщение
1. Telethon на сервере (вход под аккаунтом Сергея) получает новое сообщение в личке.
   Контакты, боты, служебные чаты Telegram и одиночные стикеры не трогает.
2. Фильтр скама считает признаки (правила из случаев Вероники, Алевтины, Никиты, Карины, Валерии).
   6 баллов и больше — скам: Claude не будится, Сергею строка в боте и команда /unscam.
3. Сервис ждёт 20 секунд (люди пишут несколькими сообщениями) и будит задачу Claude
   «Ответ в Telegram (сервер)». Каждое событие — отдельный тред в проекте «Поиск работы».
4. Claude отвечает через `POST /reply` с токеном из события. Сервис сам ставит пометку,
   не пропускает телефон и номер карты, держит лимиты (5 ответов в чат за сутки, 20 в час).
5. Сергей ответил сам — Claude молчит в этом чате сутки. Первое сообщение Сергея
   незнакомому (его отклик) паузу не ставит: на ответ HR отвечает Claude.

## Установка
С мака, когда архив `tg-autoreply.tar.gz` лежит в «Загрузках»:

    scp ~/Downloads/tg-autoreply.tar.gz vps-riga: && ssh -t vps-riga 'mkdir -p tg-autoreply && tar xzf tg-autoreply.tar.gz -C tg-autoreply && sudo bash tg-autoreply/deploy/install.sh'

Установщик спросит пароль sudo, потом по очереди (ввод скрыт): api_id и api_hash
приложения Telegram, токен бота, API-токен задачи Claude. Потом вход в Telegram:
номер, код из приложения, пароль двухэтапной проверки, если он есть.
Обновление — та же команда с новым архивом: секреты и вход он заново не спрашивает.

## Команды бота (принимает только от Сергея)
- `/status` — состояние и счётчики за сутки
- `/pause`, `/resume` — выключить и включить автоответы (первый запуск — на паузе)
- `/test` — проверить связь с Claude: через минуту-две придёт «Связь есть»
- `/unscam <чат>` — снять пометку скама; `/ignore <чат>`, `/unignore <чат>` — не отвечать в чате

## Что где на сервере
- код: `/srv/tg-autoreply/releases/<время>`, рабочий — симлинк `current`; окружение Python — `/srv/tg-autoreply/venv`
- секреты: `/etc/credstore/tg-autoreply.*` (root, 600), в процесс — через `LoadCredential=`
- настройки (не секреты): `/etc/tg-autoreply/config.env`
- сессия Telegram и состояние: `/var/lib/tg-autoreply` (700, пользователь tg-autoreply)
- HTTPS: Caddy, `/etc/caddy/sites/tg-autoreply.caddy`; наружу только /reply, /notify, /flag, /health

## Обслуживание
- журнал: `ssh vps-riga 'journalctl -u tg-autoreply -f'`
- что настроено (без значений): `ssh -t vps-riga 'sudo tg-autoreply-setup status'`
- новый токен задачи Claude: `ssh -t vps-riga 'sudo tg-autoreply-setup secrets fire_token'`
- войти в Telegram заново: `ssh -t vps-riga 'sudo tg-autoreply-setup login'`
- выключить совсем: `ssh -t vps-riga 'sudo systemctl disable --now tg-autoreply'`
- закрыть доступ к аккаунту: Telegram → Настройки → Устройства → «vps-riga (автоответы)»

## Код
`tg_autoreply/core.py` — логика без Telegram и HTTP, её проверяет `python3 tests/test_core.py`.
`rules.py` — фильтр скама и запрет телефонов и карт в ответах. `__main__.py` — Telethon,
бот, HTTP на 127.0.0.1:8787. `login.py` — вход в Telegram. `deploy/` — установщик,
юнит systemd, Caddy, шаблон настроек.
