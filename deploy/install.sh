#!/usr/bin/env bash
# Установка и обновление автоответов Telegram на vps-riga.
#
# Запуск с мака (архив уже на сервере и распакован в ~/tg-autoreply):
#   ssh -t vps-riga 'sudo bash tg-autoreply/deploy/install.sh'
#
# Повторный запуск безопасен: ставит новый релиз, а секреты и вход в Telegram,
# которые уже есть, заново не спрашивает. Устройство — как у danang-bot:
# код в /srv/tg-autoreply/releases/<время> + симлинк current, свой системный
# пользователь без входа, секреты в /etc/credstore через LoadCredential=,
# журнал в journald. Наружу смотрит только Caddy (HTTPS), сервис слушает 127.0.0.1.
set -euo pipefail

APP=tg-autoreply
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OWNER="${SUDO_USER:-bob}"
BASE=/srv/$APP
STATE=/var/lib/$APP
ETC=/etc/$APP
TS=$(date -u +%Y%m%dT%H%M%S)

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die() { printf '\nОшибка: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "запускай через sudo: sudo bash $0"
[ -f "$SRC/tg_autoreply/__main__.py" ] || die "не нашёл код рядом со скриптом ($SRC)"
id "$OWNER" >/dev/null 2>&1 || die "нет пользователя $OWNER"
. /etc/os-release
[ "${ID:-}" = ubuntu ] || die "скрипт рассчитан на Ubuntu, а тут ${ID:-неизвестно}"

say "1/8 Пакеты: python3-venv и Caddy (официальный репозиторий)"
export DEBIAN_FRONTEND=noninteractive
pkgs=()
for p in python3-venv curl gnupg debian-keyring debian-archive-keyring apt-transport-https; do
  dpkg -s "$p" >/dev/null 2>&1 || pkgs+=("$p")
done
if [ ${#pkgs[@]} -gt 0 ]; then
  apt-get update -qq
  apt-get install -y -qq "${pkgs[@]}" >/dev/null
fi
if ! command -v caddy >/dev/null 2>&1; then
  # Команды из https://caddyserver.com/docs/install (Debian, Ubuntu, Raspbian)
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    > /etc/apt/sources.list.d/caddy-stable.list
  chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy >/dev/null
fi
echo "Python $(python3 -c 'import sys; print(sys.version.split()[0])'), $(caddy version | cut -d' ' -f1)"

say "2/8 Системный пользователь $APP (без входа)"
if ! id "$APP" >/dev/null 2>&1; then
  useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin "$APP"
fi
id "$APP"

say "3/8 Код: $BASE/releases/$TS"
install -d -o "$OWNER" -g "$APP" -m 750 "$BASE" "$BASE/releases"
REL="$BASE/releases/$TS"
install -d -o "$OWNER" -g "$APP" -m 755 "$REL"
cp -r "$SRC/tg_autoreply" "$SRC/requirements.txt" "$SRC/README.md" "$SRC/deploy" "$SRC/tests" "$REL/"
find "$REL" -name __pycache__ -prune -exec rm -rf {} +
chown -R "$OWNER:$APP" "$REL"
find "$REL" -type d -exec chmod 755 {} +
find "$REL" -type f -exec chmod 644 {} +

say "4/8 Python-окружение: Telethon и aiohttp (ставит $OWNER, не сервис)"
if [ ! -x "$BASE/venv/bin/python" ]; then
  runuser -u "$OWNER" -- python3 -m venv "$BASE/venv"
fi
runuser -u "$OWNER" -- "$BASE/venv/bin/pip" install -q --disable-pip-version-check -r "$REL/requirements.txt"
runuser -u "$OWNER" -- "$BASE/venv/bin/python" -c 'import telethon, aiohttp; print("telethon", telethon.__version__, "aiohttp", aiohttp.__version__)'
ln -sfn "releases/$TS" "$BASE/current.new"
mv -Tf "$BASE/current.new" "$BASE/current"
chown -h "$OWNER:$APP" "$BASE/current"
echo "current -> releases/$TS"

say "5/8 Настройки: $ETC/config.env"
install -d -o root -g root -m 755 "$ETC"
if [ ! -f "$ETC/config.env" ]; then
  IP=$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')
  [ -n "$IP" ] || die "не понял внешний IP сервера"
  HOST="${PUBLIC_HOST:-${IP//./-}.sslip.io}"
  TRIGGER_ID="${TRIGGER_ID:-}"
  while [ -z "$TRIGGER_ID" ]; do read -r -p "ID задачи Claude (trig_…): " TRIGGER_ID; done
  sed "s/@HOST@/$HOST/; s/TRIGGER_ID/$TRIGGER_ID/" "$SRC/deploy/config.env" > "$ETC/config.env"
  chmod 644 "$ETC/config.env"
  echo "создал (адрес для Claude: https://$HOST)"
else
  echo "уже был: оставил как есть"
fi
HOST=$(sed -n 's#^PUBLIC_URL=https://\([^/]*\).*#\1#p' "$ETC/config.env")
[ -n "$HOST" ] || die "в $ETC/config.env нет PUBLIC_URL=https://…"

say "6/8 Caddy: HTTPS на https://$HOST, наружу только API автоответов"
install -d -m 755 /etc/caddy/sites
sed "s/@HOST@/$HOST/" "$SRC/deploy/Caddyfile.site" > "/etc/caddy/sites/$APP.caddy"
chmod 644 "/etc/caddy/sites/$APP.caddy"
if ! grep -qx 'import /etc/caddy/sites/\*.caddy' /etc/caddy/Caddyfile 2>/dev/null; then
  [ -f /etc/caddy/Caddyfile ] && cp -a /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.orig-$TS"
  printf '%s\n' '# Сайты — по файлу на приложение в /etc/caddy/sites/' \
                'import /etc/caddy/sites/*.caddy' > /etc/caddy/Caddyfile
  echo "Caddyfile: подключил /etc/caddy/sites/ (старый сохранён как Caddyfile.orig-$TS)"
fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 \
  || { caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile; die "Caddyfile не прошёл проверку"; }
systemctl enable -q caddy
systemctl reload-or-restart caddy
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q '^Status: active'; then
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
  echo "ufw: открыл 80 и 443 (80 нужен только для выдачи сертификата)"
fi

say "7/8 Секреты: /etc/credstore/$APP.* (root, 600), ввод скрыт"
install -o root -g root -m 755 "$SRC/deploy/tg-autoreply-setup" /usr/local/sbin/tg-autoreply-setup
install -o root -g root -m 644 "$SRC/deploy/tg-autoreply.service" "/etc/systemd/system/$APP.service"
systemctl daemon-reload
SRC_DEPLOY="$SRC/deploy" tg-autoreply-setup autoupdate
tg-autoreply-setup secrets

say "8/8 Вход в Telegram и запуск"
tg-autoreply-setup login
systemctl enable -q "$APP"
systemctl restart "$APP"
ok=""
for _ in $(seq 1 30); do
  if curl -fsS -m 3 http://127.0.0.1:8787/health >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
if [ -z "$ok" ]; then
  journalctl -u "$APP" -n 30 --no-pager
  die "сервис не ответил на 127.0.0.1:8787 — журнал выше"
fi
echo "Сервис работает: $(curl -fsS -m 3 http://127.0.0.1:8787/health)"

tls=""
for _ in $(seq 1 40); do
  if curl -fsS -m 5 --resolve "$HOST:443:127.0.0.1" "https://$HOST/health" >/dev/null 2>&1; then tls=1; break; fi
  sleep 3
done
if [ -n "$tls" ]; then
  echo "HTTPS работает: https://$HOST/health"
else
  echo "Сертификат для $HOST ещё не выдан. Caddy будет пробовать сам; последние строки его журнала:"
  journalctl -u caddy -n 15 --no-pager | grep -iE 'error|obtain|certificate|acme' || true
fi

cat <<EOF

Готово. Что дальше:
  1. Бот прислал тебе в Telegram «Автоответы запущены». Сейчас пауза.
  2. Отправь боту /test. Через минуту-две придёт «Связь есть».
  3. Тогда включи автоответы: /resume. Выключить — /pause.
Журнал: journalctl -u $APP -f        Состояние: sudo tg-autoreply-setup status
EOF
