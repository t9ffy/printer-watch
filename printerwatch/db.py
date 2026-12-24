"""SQLite-хранилище: схема, принтеры, снимки, события."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS printers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    serial TEXT NOT NULL DEFAULT '',
    community TEXT NOT NULL DEFAULT 'public',
    snmp_version TEXT NOT NULL DEFAULT '2c',
    snmp_user TEXT NOT NULL DEFAULT '',
    snmp_sec_level TEXT NOT NULL DEFAULT 'authPriv',
    snmp_auth_proto TEXT NOT NULL DEFAULT '',
    snmp_auth_pass TEXT NOT NULL DEFAULT '',
    snmp_priv_proto TEXT NOT NULL DEFAULT '',
    snmp_priv_pass TEXT NOT NULL DEFAULT '',
    connection TEXT NOT NULL DEFAULT 'network',
    monitor INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    muted_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    online INTEGER NOT NULL,
    snmp_ok INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    status_code INTEGER,
    page_count INTEGER,
    sys_descr TEXT,
    sys_uptime INTEGER,
    supplies_json TEXT NOT NULL DEFAULT '[]',
    alerts_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_snapshots_printer_ts
    ON snapshots(printer_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON snapshots(ts);

CREATE TABLE IF NOT EXISTS supplies_current (
    printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
    idx TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '',
    level INTEGER,
    max_capacity INTEGER,
    percent REAL,
    state TEXT NOT NULL DEFAULT 'unknown',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (printer_id, idx)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    printer_id INTEGER REFERENCES printers(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    dedup_key TEXT,
    sent_at TEXT,
    send_attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    resolved_at TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_open ON events(resolved_at) WHERE resolved_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_open_dedup
    ON events(dedup_key) WHERE resolved_at IS NULL AND dedup_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS cartridges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL UNIQUE COLLATE NOCASE,
    kind TEXT NOT NULL DEFAULT 'toner',
    color TEXT NOT NULL DEFAULT 'black',
    yield_pages INTEGER NOT NULL DEFAULT 0,
    stock_qty INTEGER NOT NULL DEFAULT 0,
    min_stock INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS installs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
    cartridge_id INTEGER REFERENCES cartridges(id) ON DELETE SET NULL,
    model TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT 'black',
    installed_at TEXT NOT NULL,
    removed_at TEXT,
    pages_at_install INTEGER,
    pages_at_remove INTEGER,
    notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_installs_printer ON installs(printer_id, removed_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_installs_open
    ON installs(printer_id, color) WHERE removed_at IS NULL;

CREATE TABLE IF NOT EXISTS stock_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cartridge_id INTEGER NOT NULL REFERENCES cartridges(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    qty INTEGER NOT NULL,
    reason TEXT NOT NULL,
    printer_id INTEGER REFERENCES printers(id) ON DELETE SET NULL,
    install_id INTEGER REFERENCES installs(id) ON DELETE SET NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_stock_moves_cartridge ON stock_moves(cartridge_id, ts DESC);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def connect(settings: Settings) -> sqlite3.Connection:
    path: Path = settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


@contextmanager
def session(settings: Settings) -> Iterator[sqlite3.Connection]:
    """Соединение, которое закрывается на выходе из with."""
    conn = connect(settings)
    try:
        yield conn
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(printers)")}
    additions = {
        "connection": "TEXT NOT NULL DEFAULT 'network'",
        "monitor": "INTEGER NOT NULL DEFAULT 1",
        "notes": "TEXT NOT NULL DEFAULT ''",
        "snmp_user": "TEXT NOT NULL DEFAULT ''",
        "snmp_sec_level": "TEXT NOT NULL DEFAULT 'authPriv'",
        "snmp_auth_proto": "TEXT NOT NULL DEFAULT ''",
        "snmp_auth_pass": "TEXT NOT NULL DEFAULT ''",
        "snmp_priv_proto": "TEXT NOT NULL DEFAULT ''",
        "snmp_priv_pass": "TEXT NOT NULL DEFAULT ''",
    }
    for name, ddl in additions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE printers ADD COLUMN {name} {ddl}")
    conn.commit()


def init_db(settings: Settings) -> None:
    with session(settings) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.execute("PRAGMA user_version=2")
        conn.commit()


# ---------------------------------------------------------------- settings


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


# ---------------------------------------------------------------- printers


def upsert_printer(
    conn: sqlite3.Connection,
    *,
    ip: str,
    name: str,
    location: str = "",
    model: str = "",
    serial: str = "",
    community: str = "public",
    snmp_version: str = "2c",
    snmp_user: str = "",
    snmp_sec_level: str = "authPriv",
    snmp_auth_proto: str = "",
    snmp_auth_pass: str = "",
    snmp_priv_proto: str = "",
    snmp_priv_pass: str = "",
    connection: str = "network",
    monitor: bool = True,
    notes: str = "",
    enabled: bool = True,
    update_name: bool = False,
) -> int:
    """Добавить принтер или обновить технические поля.

    Имя и место по умолчанию не перезаписываются: их правят вручную, а
    повторный discover/init не должен затирать пользовательские названия.
    """
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO printers(ip, name, location, model, serial, community,
                             snmp_version, snmp_user, snmp_sec_level,
                             snmp_auth_proto, snmp_auth_pass,
                             snmp_priv_proto, snmp_priv_pass,
                             connection, monitor, notes,
                             enabled, created_at, updated_at)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ip) DO UPDATE SET
            name=CASE WHEN ? THEN excluded.name ELSE printers.name END,
            location=CASE WHEN ? THEN excluded.location ELSE printers.location END,
            model=CASE WHEN excluded.model != '' THEN excluded.model ELSE printers.model END,
            serial=CASE WHEN excluded.serial != '' THEN excluded.serial ELSE printers.serial END,
            community=excluded.community,
            snmp_version=excluded.snmp_version,
            snmp_user=excluded.snmp_user,
            snmp_sec_level=excluded.snmp_sec_level,
            snmp_auth_proto=excluded.snmp_auth_proto,
            snmp_auth_pass=excluded.snmp_auth_pass,
            snmp_priv_proto=excluded.snmp_priv_proto,
            snmp_priv_pass=excluded.snmp_priv_pass,
            connection=excluded.connection,
            monitor=excluded.monitor,
            notes=excluded.notes,
            enabled=excluded.enabled,
            updated_at=excluded.updated_at
        """,
        (
            ip,
            name,
            location,
            model,
            serial,
            community,
            snmp_version,
            snmp_user,
            snmp_sec_level,
            snmp_auth_proto,
            snmp_auth_pass,
            snmp_priv_proto,
            snmp_priv_pass,
            connection,
            int(monitor),
            notes,
            int(enabled),
            now,
            now,
            int(update_name),
            int(update_name),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM printers WHERE ip=?", (ip,)).fetchone()
    return int(row["id"])


def update_printer_meta(
    conn: sqlite3.Connection,
    printer_id: int,
    *,
    name: str | None = None,
    location: str | None = None,
) -> None:
    if name:
        conn.execute(
            "UPDATE printers SET name=? WHERE id=?", (name.strip(), printer_id)
        )
    if location is not None:
        conn.execute(
            "UPDATE printers SET location=? WHERE id=?", (location.strip(), printer_id)
        )
    conn.execute(
        "UPDATE printers SET updated_at=? WHERE id=?", (utc_now_iso(), printer_id)
    )
    conn.commit()


def update_printer_info(
    conn: sqlite3.Connection, printer_id: int, model: str, serial: str
) -> None:
    conn.execute(
        "UPDATE printers SET model=CASE WHEN ?!='' THEN ? ELSE model END, "
        "serial=CASE WHEN ?!='' THEN ? ELSE serial END, updated_at=? WHERE id=?",
        (model, model, serial, serial, utc_now_iso(), printer_id),
    )
    conn.commit()


def list_printers(
    conn: sqlite3.Connection, enabled_only: bool = True
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM printers"
    if enabled_only:
        sql += " WHERE enabled=1"
    sql += " ORDER BY ip"
    return list(conn.execute(sql))


def pollable_printers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM printers WHERE enabled=1 AND monitor=1 "
            "AND connection='network' ORDER BY ip"
        )
    )


def get_printer(conn: sqlite3.Connection, ref: str | int) -> sqlite3.Row | None:
    if isinstance(ref, int) or (
        isinstance(ref, str) and ref.isdigit() and "." not in ref
    ):
        row = conn.execute("SELECT * FROM printers WHERE id=?", (int(ref),)).fetchone()
        if row:
            return row
    text = str(ref).strip()
    row = conn.execute("SELECT * FROM printers WHERE ip=?", (text,)).fetchone()
    if row:
        return row
    row = conn.execute(
        "SELECT * FROM printers WHERE name=? COLLATE NOCASE", (text,)
    ).fetchone()
    if row:
        return row
    if len(text) >= 3:
        row = conn.execute(
            "SELECT * FROM printers WHERE name LIKE ? COLLATE NOCASE ORDER BY ip LIMIT 1",
            (f"%{text}%",),
        ).fetchone()
    return row


def set_printer_mute(
    conn: sqlite3.Connection, printer_id: int, until: str | None
) -> None:
    conn.execute(
        "UPDATE printers SET muted_until=?, updated_at=? WHERE id=?",
        (until, utc_now_iso(), printer_id),
    )
    conn.commit()


def is_muted(printer: sqlite3.Row | dict[str, Any]) -> bool:
    # Для sqlite3.Row `in` проверяет значения, поэтому берём именно keys().
    keys = printer.keys() if hasattr(printer, "keys") else printer
    until = parse_iso(printer["muted_until"]) if "muted_until" in keys else None
    return bool(until and until > utc_now())


# ---------------------------------------------------------------- snapshots


def insert_snapshot(
    conn: sqlite3.Connection,
    *,
    printer_id: int,
    online: bool,
    snmp_ok: bool,
    status: str,
    status_code: int | None,
    page_count: int | None,
    sys_descr: str,
    sys_uptime: int | None,
    supplies_json: str,
    alerts_json: str,
    ts: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO snapshots(printer_id, ts, online, snmp_ok, status, status_code,
                              page_count, sys_descr, sys_uptime, supplies_json, alerts_json)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            printer_id,
            ts or utc_now_iso(),
            int(online),
            int(snmp_ok),
            status,
            status_code,
            page_count,
            sys_descr,
            sys_uptime,
            supplies_json,
            alerts_json,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def latest_snapshot(conn: sqlite3.Connection, printer_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM snapshots WHERE printer_id=? ORDER BY ts DESC, id DESC LIMIT 1",
        (printer_id,),
    ).fetchone()


def latest_snapshots(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT s.* FROM snapshots s
        JOIN (
            SELECT printer_id, MAX(id) AS max_id FROM snapshots GROUP BY printer_id
        ) latest ON latest.max_id = s.id
        """
    ).fetchall()
    return {int(row["printer_id"]): row for row in rows}


def replace_current_supplies(
    conn: sqlite3.Connection, printer_id: int, supplies: Sequence[dict[str, Any]]
) -> None:
    now = utc_now_iso()
    keep = [str(item["idx"]) for item in supplies]
    with conn:
        for item in supplies:
            conn.execute(
                """
                INSERT INTO supplies_current(printer_id, idx, description, kind, color,
                                             level, max_capacity, percent, state, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(printer_id, idx) DO UPDATE SET
                    description=excluded.description,
                    kind=excluded.kind,
                    color=excluded.color,
                    level=excluded.level,
                    max_capacity=excluded.max_capacity,
                    percent=excluded.percent,
                    state=excluded.state,
                    updated_at=excluded.updated_at
                """,
                (
                    printer_id,
                    item["idx"],
                    item.get("description", ""),
                    item.get("kind", ""),
                    item.get("color", ""),
                    item.get("level"),
                    item.get("max_capacity"),
                    item.get("percent"),
                    item.get("state", "unknown"),
                    now,
                ),
            )
        if keep:
            placeholders = ",".join("?" for _ in keep)
            conn.execute(
                f"DELETE FROM supplies_current WHERE printer_id=? AND idx NOT IN ({placeholders})",
                (printer_id, *keep),
            )
        else:
            conn.execute(
                "DELETE FROM supplies_current WHERE printer_id=?", (printer_id,)
            )


def current_supplies(conn: sqlite3.Connection, printer_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM supplies_current WHERE printer_id=? ORDER BY idx",
            (printer_id,),
        )
    )


def prune_history(conn: sqlite3.Connection, retention_days: int) -> tuple[int, int]:
    cutoff = (utc_now() - timedelta(days=retention_days)).isoformat(timespec="seconds")
    snaps = conn.execute("DELETE FROM snapshots WHERE ts < ?", (cutoff,)).rowcount
    events = conn.execute(
        "DELETE FROM events WHERE ts < ? AND resolved_at IS NOT NULL", (cutoff,)
    ).rowcount
    conn.commit()
    return snaps, events


def snapshots_since(conn: sqlite3.Connection, since_iso: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT printer_id, ts, page_count FROM snapshots "
            "WHERE ts >= ? AND page_count IS NOT NULL ORDER BY printer_id, ts, id",
            (since_iso,),
        )
    )


# ---------------------------------------------------------------- events


def add_event(
    conn: sqlite3.Connection,
    *,
    printer_id: int | None,
    type_: str,
    severity: str,
    message: str,
    dedup_key: str | None = None,
    meta: dict[str, Any] | None = None,
) -> int | None:
    """Добавить событие. Возвращает id, либо None если такое уже открыто."""
    if dedup_key:
        existing = conn.execute(
            "SELECT id FROM events WHERE dedup_key=? AND resolved_at IS NULL",
            (dedup_key,),
        ).fetchone()
        if existing:
            return None
    try:
        cur = conn.execute(
            "INSERT INTO events(printer_id, ts, type, severity, message, dedup_key, meta_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                printer_id,
                utc_now_iso(),
                type_,
                severity,
                message,
                dedup_key,
                _json(meta or {}),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    except sqlite3.IntegrityError:
        return None


def resolve_event(conn: sqlite3.Connection, dedup_key: str) -> int:
    cur = conn.execute(
        "UPDATE events SET resolved_at=? WHERE dedup_key=? AND resolved_at IS NULL",
        (utc_now_iso(), dedup_key),
    )
    conn.commit()
    return cur.rowcount


def resolve_prefix(
    conn: sqlite3.Connection, prefix: str, keep: Iterable[str] = ()
) -> int:
    keep_set = set(keep)
    rows = conn.execute(
        "SELECT id, dedup_key FROM events WHERE dedup_key LIKE ? AND resolved_at IS NULL",
        (prefix + "%",),
    ).fetchall()
    ids = [int(r["id"]) for r in rows if r["dedup_key"] not in keep_set]
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    conn.execute(
        f"UPDATE events SET resolved_at=? WHERE id IN ({marks})", (utc_now_iso(), *ids)
    )
    conn.commit()
    return len(ids)


def get_open_event(conn: sqlite3.Connection, dedup_key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM events WHERE dedup_key=? AND resolved_at IS NULL", (dedup_key,)
    ).fetchone()


def list_events(
    conn: sqlite3.Connection,
    *,
    limit: int = 30,
    only_open: bool = False,
    printer_id: int | None = None,
) -> list[sqlite3.Row]:
    sql = (
        "SELECT e.*, p.name AS printer_name, p.ip AS printer_ip FROM events e "
        "LEFT JOIN printers p ON p.id=e.printer_id"
    )
    where: list[str] = []
    params: list[Any] = []
    if only_open:
        where.append("e.resolved_at IS NULL")
    if printer_id is not None:
        where.append("e.printer_id=?")
        params.append(printer_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY e.ts DESC, e.id DESC LIMIT ?"
    params.append(limit)
    return list(conn.execute(sql, params))


def unsent_events(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT e.*, p.name AS printer_name, p.ip AS printer_ip, p.muted_until "
            "FROM events e LEFT JOIN printers p ON p.id=e.printer_id "
            "WHERE e.sent_at IS NULL AND e.send_attempts < 5 "
            "ORDER BY e.id LIMIT ?",
            (limit,),
        )
    )


def mark_event_sent(
    conn: sqlite3.Connection, event_id: int, error: str | None = None
) -> None:
    if error:
        conn.execute(
            "UPDATE events SET send_attempts=send_attempts+1, last_error=? WHERE id=?",
            (error[:500], event_id),
        )
    else:
        conn.execute(
            "UPDATE events SET sent_at=?, last_error=NULL WHERE id=?",
            (utc_now_iso(), event_id),
        )
    conn.commit()


def skip_old_unsent_events(conn: sqlite3.Connection, older_than_hours: int = 24) -> int:
    cutoff = (utc_now() - timedelta(hours=older_than_hours)).isoformat(
        timespec="seconds"
    )
    cur = conn.execute(
        "UPDATE events SET sent_at=? WHERE sent_at IS NULL AND ts < ?",
        (utc_now_iso(), cutoff),
    )
    conn.commit()
    return cur.rowcount


def count_open_events(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM events WHERE resolved_at IS NULL"
    ).fetchone()
    return int(row["c"] if row else 0)


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
