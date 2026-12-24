#!/bin/sh
set -e

# Идемпотентно создаём/обновляем БД и импортируем конфиги.
# Ошибки импорта (например, ещё нет printers.yaml) не должны мешать старту.
python -m printerwatch init >/dev/null 2>&1 || true

exec "$@"
