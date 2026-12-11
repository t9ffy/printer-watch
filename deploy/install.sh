#!/usr/bin/env bash
# Установка printerwatch на Debian/Ubuntu VM под systemd.
# Запускать из корня репозитория: sudo ./deploy/install.sh
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Нужны права root: sudo ./deploy/install.sh" >&2
  exit 1
fi

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="/opt/printerwatch"
CONF="/etc/printerwatch"
DATA="/var/lib/printerwatch"

id printerwatch >/dev/null 2>&1 || useradd --system --home "$DEST" --shell /usr/sbin/nologin printerwatch
install -d -o printerwatch -g printerwatch "$DEST" "$DATA"
install -d -m 755 "$CONF"

if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete \
    --exclude '.venv' --exclude 'data' --exclude '__pycache__' --exclude '.git' \
    "$SRC/" "$DEST/"
else
  cp -a "$SRC/." "$DEST/"
fi

cp -n "$DEST/config/printers.yaml" "$CONF/printers.yaml" || true
cp -n "$DEST/config/cartridges.yaml" "$CONF/cartridges.yaml" || true
cp -n "$DEST/deploy/printerwatch.env.example" "$CONF/printerwatch.env" || true
cp "$DEST/deploy/printerwatch.service" /etc/systemd/system/printerwatch.service

if [[ ! -x "$DEST/.venv/bin/python" ]]; then
  # В cloud-образах Ubuntu python3-venv часто отсутствует
  python3 -m venv "$DEST/.venv" 2>/dev/null || {
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv
    python3 -m venv "$DEST/.venv"
  }
fi
"$DEST/.venv/bin/pip" install --quiet --upgrade pip
"$DEST/.venv/bin/pip" install --quiet -e "$DEST"

chown -R printerwatch:printerwatch "$DEST" "$DATA"
chown root:printerwatch "$CONF/printerwatch.env"
chmod 640 "$CONF/printerwatch.env"

sudo -u printerwatch env \
  PRINTERWATCH_DB="$DATA/printerwatch.db" \
  PRINTERWATCH_PRINTERS="$CONF/printers.yaml" \
  PRINTERWATCH_CARTRIDGES="$CONF/cartridges.yaml" \
  "$DEST/.venv/bin/python" -m printerwatch init

systemctl daemon-reload
systemctl enable --now printerwatch

cat <<EOF

Готово. Дальше:
  1. Впишите TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID:
       sudo nano $CONF/printerwatch.env
  2. Перезапустите:
       sudo systemctl restart printerwatch
  3. Проверьте:
       systemctl status printerwatch
       journalctl -u printerwatch -n 50 --no-pager
  4. Веб-страница: http://<IP-VM>:8090 (порт задаётся в env)

База: $DATA/printerwatch.db
EOF
