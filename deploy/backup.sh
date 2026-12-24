#!/usr/bin/env bash
# Резервное копирование printerwatch:
#   1) SQLite-база printerwatch (безопасно на работающем сервисе, через
#      `python -m printerwatch backup`, т.е. sqlite3 backup API);
#   2) PostgreSQL база Zabbix (pg_dump под пользователем postgres).
# Запускается systemd-таймером printerwatch-backup.timer (root, ежедневно 03:00).
# Ротация: храним бэкапы каждого вида не старше 14 дней.
#
# Переопределяемые переменные окружения:
#   BACKUP_DIR             каталог бэкапов (по умолчанию /var/backups/printerwatch)
#   RETENTION_DAYS         сколько дней хранить (по умолчанию 14)
#   PRINTERWATCH_DB        путь к SQLite (по умолчанию /var/lib/printerwatch/printerwatch.db)
#   PRINTERWATCH_PYTHON    python из venv (по умолчанию /opt/printerwatch/.venv/bin/python)
#   ZABBIX_DB              имя БД Zabbix в PostgreSQL (по умолчанию zabbix)
#   RUN_USER               пользователь сервиса printerwatch (по умолчанию printerwatch)
#
# Выход: 0 — успех, ненулевой код — ошибка (подробности в journalctl -u printerwatch-backup).
set -Eeuo pipefail
IFS=$'\n\t'
umask 027

BACKUP_DIR="${BACKUP_DIR:-/var/backups/printerwatch}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
DB_PATH="${PRINTERWATCH_DB:-/var/lib/printerwatch/printerwatch.db}"
PYTHON="${PRINTERWATCH_PYTHON:-/opt/printerwatch/.venv/bin/python}"
ZABBIX_DB="${ZABBIX_DB:-zabbix}"
RUN_USER="${RUN_USER:-printerwatch}"
KEEP_OWNER="${KEEP_OWNER:-printerwatch}"

TODAY="$(date +%F)"

# Временные файлы, которые надо удалить при любом завершении.
TMP_SQLITE=""
TMP_GZ=""
TMP_WORKDIR=""

# ------------------------------------------------------------------ утилиты
log() {
  printf '%s %s\n' "$(date '+%F %T')" "$*"
}

die() {
  printf '%s ERROR: %s\n' "$(date '+%F %T')" "$*" >&2
  exit 1
}

on_error() {
  local code=$?
  printf '%s ERROR: backup.sh прерван на строке %s (код %s)\n' \
    "$(date '+%F %T')" "$1" "$code" >&2
  exit "$code"
}

cleanup() {
  if [[ -n "$TMP_SQLITE" ]]; then
    rm -f -- "$TMP_SQLITE"
  fi
  if [[ -n "$TMP_GZ" ]]; then
    rm -f -- "$TMP_GZ"
  fi
  if [[ -n "$TMP_WORKDIR" ]]; then
    rm -rf -- "$TMP_WORKDIR"
  fi
}

trap 'on_error $LINENO' ERR
trap cleanup EXIT

# Размер файла в человекочитаемом виде для лога.
human_size() {
  local path="$1"
  local bytes
  bytes="$(stat -c %s -- "$path")"
  if (( bytes >= 1048576 )); then
    printf '%s байт (%s МБ)' "$bytes" "$(( bytes / 1048576 ))"
  elif (( bytes >= 1024 )); then
    printf '%s байт (%s КБ)' "$bytes" "$(( bytes / 1024 ))"
  else
    printf '%s байт' "$bytes"
  fi
}

# Запуск команды от имени пользователя сервиса printerwatch
# (чтобы sqlite не создавал -wal/-shm от root и не ломал доступ сервису).
run_as_service() {
  if command -v runuser >/dev/null 2>&1; then
    runuser -u "$RUN_USER" -- "$@"
  else
    sudo -u "$RUN_USER" -- "$@"
  fi
}

# ------------------------------------------------------------------ проверки
[[ ${EUID} -eq 0 ]] || die "Нужны права root (запуск из systemd или sudo)"
command -v gzip >/dev/null 2>&1 || die "Не найдена команда gzip"
command -v find >/dev/null 2>&1 || die "Не найдена команда find"
command -v sudo >/dev/null 2>&1 || die "Не найдена команда sudo"
[[ -x "$PYTHON" ]] || die "Не найден python: $PYTHON"
[[ -r "$DB_PATH" ]] || die "Не найдена БД printerwatch: $DB_PATH"
[[ "$ZABBIX_DB" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "Некорректное имя БД Zabbix: $ZABBIX_DB"
[[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] || die "RETENTION_DAYS должно быть числом"

# Каталог бэкапов. Пользователю сервиса нужен только проход (x) в каталог,
# чтобы работать в своём временном подкаталоге при копировании SQLite.
mkdir -p -- "$BACKUP_DIR"
if getent group "$KEEP_OWNER" >/dev/null 2>&1; then
  chown root:"$KEEP_OWNER" -- "$BACKUP_DIR"
  chmod 750 -- "$BACKUP_DIR"
else
  chown root:root -- "$BACKUP_DIR"
  chmod 700 -- "$BACKUP_DIR"
fi

# Защита от параллельного запуска (например, ручной запуск во время таймера).
exec 9>"$BACKUP_DIR/.backup.lock"
chmod 600 "$BACKUP_DIR/.backup.lock"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || die "Уже выполняется другой экземпляр backup.sh"
fi

log "Старт резервного копирования -> $BACKUP_DIR"

# ------------------------------------------------------------------ SQLite
backup_sqlite() {
  local target="$BACKUP_DIR/printerwatch-$TODAY.db.gz"
  local tmp_gz="$BACKUP_DIR/.printerwatch-$TODAY.db.gz.tmp"
  local workdir tmp_db

  # Рабочий каталог от имени printerwatch: sqlite3 при копировании создаёт
  # рядом с файлом назначения журнал (-journal), поэтому писать надо в каталог,
  # доступный пользователю сервиса. Сам BACKUP_DIR для него только на чтение/проход.
  rm -f -- "$tmp_gz"
  workdir="$(mktemp -d "$BACKUP_DIR/.work-XXXXXX")"
  TMP_WORKDIR="$workdir"
  chown "$RUN_USER:$RUN_USER" -- "$workdir"
  chmod 700 -- "$workdir"
  tmp_db="$workdir/printerwatch-$TODAY.db"
  TMP_SQLITE="$tmp_db"

  # Безопасная копия «на лету» через sqlite3 backup API (команда printerwatch backup).
  run_as_service env \
    PYTHONDONTWRITEBYTECODE=1 \
    PRINTERWATCH_DB="$DB_PATH" \
    "$PYTHON" -m printerwatch backup "$tmp_db"

  [[ -s "$tmp_db" ]] || die "Пустой файл резервной копии SQLite: $tmp_db"

  gzip -9 -c -- "$tmp_db" > "$tmp_gz"
  TMP_GZ="$tmp_gz" # временный архив также надо убрать при ошибке
  gzip -t -- "$tmp_gz" || die "Повреждён архив: $tmp_gz"

  if getent group "$KEEP_OWNER" >/dev/null 2>&1; then
    chown root:"$KEEP_OWNER" -- "$tmp_gz"
  fi
  chmod 640 -- "$tmp_gz"
  mv -f -- "$tmp_gz" "$target"
  TMP_GZ=""

  # Исходный несжатый файл и рабочий каталог больше не нужны.
  rm -rf -- "$workdir"
  TMP_SQLITE=""
  TMP_WORKDIR=""

  log "SQLite: создан $target, размер $(human_size "$target")"
}

# ------------------------------------------------------------------ Zabbix PostgreSQL
backup_zabbix() {
  local target="$BACKUP_DIR/zabbix-$TODAY.sql.gz"
  local tmp_gz="$BACKUP_DIR/.zabbix-$TODAY.sql.gz.tmp"

  rm -f -- "$tmp_gz"
  TMP_GZ="$tmp_gz"

  # pipefail: ошибка pg_dump (например, нет БД) приведёт к ненулевому коду.
  sudo -u postgres pg_dump -- "$ZABBIX_DB" | gzip -9 > "$tmp_gz"

  [[ -s "$tmp_gz" ]] || die "Пустой дамп PostgreSQL: $tmp_gz"
  gzip -t -- "$tmp_gz" || die "Повреждён архив: $tmp_gz"

  if getent group "$KEEP_OWNER" >/dev/null 2>&1; then
    chown root:"$KEEP_OWNER" -- "$tmp_gz"
  fi
  chmod 640 -- "$tmp_gz"
  mv -f -- "$tmp_gz" "$target"
  TMP_GZ=""

  log "Zabbix PostgreSQL ($ZABBIX_DB): создан $target, размер $(human_size "$target")"
}

# ------------------------------------------------------------------ ротация
rotate() {
  local pattern="$1"
  local removed=0
  local old

  while IFS= read -r -d '' old; do
    rm -f -- "$old"
    log "Ротация: удалён старый бэкап $old"
    removed=$((removed + 1))
  done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name "$pattern" \
             -mtime +"$RETENTION_DAYS" -print0)

  log "Ротация $pattern: удалено файлов: $removed (храним $RETENTION_DAYS дн.)"
}

backup_sqlite
backup_zabbix

rotate 'printerwatch-*.db.gz'
rotate 'zabbix-*.sql.gz'

log "Готово: резервное копирование завершено успешно"
