"""Конфигурация printerwatch: .env, переменные окружения, пути."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent


def load_dotenv(path: Path) -> None:
    """Простой парсер .env без внешних зависимостей."""
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value[:1] == value[-1:] and value[:1] in ("'", '"') and len(value) >= 2:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name, "1" if default else "0").lower()
    return value in ("1", "true", "yes", "on", "да")


def _path(value: str, default: Path) -> Path:
    if not value:
        return default
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


@dataclass(slots=True)
class Settings:
    db_path: Path
    printers_config: Path
    cartridges_config: Path
    poll_interval: int = 300
    snmp_timeout: float = 3.0
    snmp_retries: int = 1
    snmp_community: str = "public"
    hp_web: bool = True
    retention_days: int = 180
    telegram_token: str = ""
    telegram_chat_id: str = ""
    telegram_admin_ids: tuple[int, ...] = ()
    digest_enabled: bool = True
    digest_time: str = "09:00"
    web_enabled: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = 8090
    web_edit_token: str = ""
    zabbix_server: str = ""
    replace_jump: float = 25.0
    auto_stock: bool = True
    tz_name: str = "Europe/Moscow"
    low_warn: float = 15.0
    low_crit: float = 5.0
    _tz: tzinfo | None = field(default=None, init=False, repr=False)

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv(PROJECT_ROOT / ".env")
        admins: list[int] = []
        for chunk in _env("TELEGRAM_ADMIN_IDS").replace(";", ",").split(","):
            chunk = chunk.strip()
            if chunk.lstrip("-").isdigit():
                admins.append(int(chunk))
        return cls(
            db_path=_path(
                _env("PRINTERWATCH_DB"), PROJECT_ROOT / "data" / "printerwatch.db"
            ),
            printers_config=_path(
                _env("PRINTERWATCH_PRINTERS"), PROJECT_ROOT / "config" / "printers.yaml"
            ),
            cartridges_config=_path(
                _env("PRINTERWATCH_CARTRIDGES"),
                PROJECT_ROOT / "config" / "cartridges.yaml",
            ),
            poll_interval=max(30, _env_int("PRINTERWATCH_POLL_INTERVAL", 300)),
            snmp_timeout=max(0.5, _env_float("PRINTERWATCH_SNMP_TIMEOUT", 3.0)),
            snmp_retries=max(0, _env_int("PRINTERWATCH_SNMP_RETRIES", 1)),
            snmp_community=_env("PRINTERWATCH_SNMP_COMMUNITY", "public"),
            hp_web=_env_bool("PRINTERWATCH_HP_WEB", True),
            retention_days=max(1, _env_int("PRINTERWATCH_RETENTION_DAYS", 180)),
            telegram_token=_env("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_env("TELEGRAM_CHAT_ID"),
            telegram_admin_ids=tuple(dict.fromkeys(admins)),
            digest_enabled=_env_bool("PRINTERWATCH_DIGEST", True),
            digest_time=_env("PRINTERWATCH_DIGEST_TIME", "09:00"),
            web_enabled=_env_bool("PRINTERWATCH_WEB", True),
            web_host=_env("PRINTERWATCH_WEB_HOST", "127.0.0.1"),
            web_port=_env_int("PRINTERWATCH_WEB_PORT", 8090),
            web_edit_token=_env("PRINTERWATCH_WEB_EDIT_TOKEN"),
            zabbix_server=_env("PRINTERWATCH_ZABBIX"),
            replace_jump=max(5.0, _env_float("PRINTERWATCH_REPLACE_JUMP", 25.0)),
            auto_stock=_env_bool("PRINTERWATCH_AUTO_STOCK", True),
            tz_name=_env("PRINTERWATCH_TZ", "Europe/Moscow"),
            low_warn=max(1.0, _env_float("PRINTERWATCH_LOW_WARN", 15.0)),
            low_crit=max(0.0, _env_float("PRINTERWATCH_LOW_CRIT", 5.0)),
        )

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_token and self.telegram_chat_id)

    @property
    def tz(self) -> tzinfo:
        if self._tz is None:
            try:
                self._tz = ZoneInfo(self.tz_name)
            except (ZoneInfoNotFoundError, ValueError):
                self._tz = timezone(timedelta(hours=3), name="MSK")
        return self._tz

    def local_now(self) -> datetime:
        return datetime.now(self.tz)

    def digest_at(self) -> time:
        try:
            hour, minute = self.digest_time.replace(".", ":").split(":", 1)
            return time(int(hour), int(minute))
        except (ValueError, AttributeError):
            return time(9, 0)

    def is_authorized(self, chat_id: int | str) -> bool:
        allowed = set(self.telegram_admin_ids)
        if self.telegram_chat_id.lstrip("-").isdigit():
            allowed.add(int(self.telegram_chat_id))
        if not allowed:
            # Ничего не настроено: разрешаем только чтение, мутации всё равно
            # потребуют явного chat_id в конфиге.
            return True
        return int(chat_id) in allowed
