"""Опрос принтеров, запись снимков и детектирование событий."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from typing import Any

from . import db
from .config import Settings
from .snmp import Snapshot, SnmpClient, Supply, tcp_probe

log = logging.getLogger(__name__)

WATCHED_KINDS = {"toner", "ink", "drum", "developer"}
COLOR_RU = {
    "black": "чёрный",
    "cyan": "голубой",
    "magenta": "пурпурный",
    "yellow": "жёлтый",
    "drum": "барабан",
    "waste": "отработка",
    "fuser": "печка",
    "developer": "девелопер",
}


COLOR_HINTS = {
    "black": ("черн", "чёрн", "black"),
    "cyan": ("голуб", "cyan", "синий"),
    "magenta": ("пурпур", "magenta", "красн"),
    "yellow": ("жёлт", "желт", "yellow"),
}


def _supply_label(supply: Supply) -> str:
    kind = {
        "toner": "Тонер",
        "ink": "Чернила",
        "drum": "Барабан",
        "developer": "Девелопер",
    }.get(supply.kind, supply.kind or "Расходник")
    color = COLOR_RU.get(supply.color, supply.color)
    desc = supply.description.strip()
    if color and not any(
        hint in desc.lower() for hint in COLOR_HINTS.get(supply.color, ())
    ):
        label = f"{kind} ({color})"
    else:
        label = kind
    if desc:
        label += f" {desc}"
    return label


def _band(supply: Supply, settings: Settings) -> str | None:
    if supply.kind not in WATCHED_KINDS or supply.percent is None:
        return None
    if supply.percent <= settings.low_crit:
        return "critical"
    if supply.percent <= settings.low_warn:
        return "low"
    return "ok"


def _prev_supplies(snapshot: Any) -> dict[str, dict[str, Any]]:
    if not snapshot:
        return {}
    try:
        items = json.loads(snapshot["supplies_json"] or "[]")
    except (json.JSONDecodeError, TypeError, KeyError):
        return {}
    return {str(item.get("idx")): item for item in items if isinstance(item, dict)}


async def poll_one(
    settings: Settings,
    printer: Any,
    client: SnmpClient | None = None,
    *,
    probe_tcp: bool = True,
) -> Snapshot:
    client = client or SnmpClient(settings)
    printer_dict = dict(printer)
    snap = await client.collect(printer_dict)
    if not snap.snmp_ok and probe_tcp:
        reachable, port = await tcp_probe(snap.ip)
        snap.online = reachable
        snap.tcp_port = port
        if reachable:
            snap.status = "Нет ответа SNMP"
        else:
            snap.status = "Недоступен"
    _persist(settings, printer_dict, snap)
    return snap


async def poll_all(
    settings: Settings,
    *,
    refs: Iterable[str] | None = None,
    client: SnmpClient | None = None,
    concurrency: int = 8,
) -> list[Snapshot]:
    client = client or SnmpClient(settings)
    with db.session(settings) as conn:
        if refs:
            printers = []
            for ref in refs:
                printer = db.get_printer(conn, ref)
                if not printer:
                    log.warning("Принтер %s не найден", ref)
                elif printer["connection"] == "usb" or not printer["monitor"]:
                    log.warning("Принтер %s не опрашивается по сети (USB/вручную)", ref)
                else:
                    printers.append(printer)
        else:
            printers = db.pollable_printers(conn)
    sem = asyncio.Semaphore(concurrency)

    async def run(printer: Any) -> Snapshot:
        async with sem:
            return await poll_one(settings, printer, client)

    results = await asyncio.gather(*(run(p) for p in printers), return_exceptions=True)
    snapshots: list[Snapshot] = []
    for printer, result in zip(printers, results):
        if isinstance(result, Exception):
            log.exception("Ошибка опроса %s: %s", printer["ip"], result)
            continue
        snapshots.append(result)
    return snapshots


def _persist(settings: Settings, printer: Any, snap: Snapshot) -> None:
    printer_id = int(printer["id"])
    with db.session(settings) as conn:
        prev = db.latest_snapshot(conn, printer_id)
        db.insert_snapshot(
            conn,
            printer_id=printer_id,
            online=snap.online,
            snmp_ok=snap.snmp_ok,
            status=snap.status,
            status_code=snap.status_code,
            page_count=snap.page_count,
            sys_descr=snap.sys_descr,
            sys_uptime=snap.sys_uptime,
            supplies_json=json.dumps(
                [s.to_dict() for s in snap.supplies], ensure_ascii=False
            ),
            alerts_json=json.dumps(
                [a.to_dict() for a in snap.alerts], ensure_ascii=False
            ),
        )
        if snap.model or snap.serial:
            db.update_printer_info(conn, printer_id, snap.model, snap.serial)
        if snap.snmp_ok and snap.supplies:
            db.replace_current_supplies(
                conn, printer_id, [s.to_dict() for s in snap.supplies]
            )
        _events(conn, settings, printer_id, snap, prev, str(printer["name"]))


def _events(
    conn: Any,
    settings: Settings,
    printer_id: int,
    snap: Snapshot,
    prev: Any,
    name: str,
) -> None:
    if not snap.online:
        db.add_event(
            conn,
            printer_id=printer_id,
            type_="offline",
            severity="critical",
            message=f"Принтер {name} ({snap.ip}) недоступен",
            dedup_key=f"offline:{printer_id}",
        )
        return

    if snap.snmp_ok:
        db.resolve_event(conn, f"offline:{printer_id}")
        db.resolve_event(conn, f"snmp:{printer_id}")
        if prev is not None and not prev["online"]:
            db.add_event(
                conn,
                printer_id=printer_id,
                type_="online",
                severity="info",
                message=f"Принтер {name} ({snap.ip}) снова онлайн",
            )
    else:
        db.add_event(
            conn,
            printer_id=printer_id,
            type_="snmp_error",
            severity="warning",
            message=(
                f"Принтер {name} ({snap.ip}) отвечает по сети, но не по SNMP. "
                "Проверьте community/ACL."
            ),
            dedup_key=f"snmp:{printer_id}",
        )
        return

    if (
        prev
        and prev["page_count"]
        and snap.page_count
        and snap.page_count < int(prev["page_count"]) - 100
    ):
        db.add_event(
            conn,
            printer_id=printer_id,
            type_="counter_reset",
            severity="info",
            message=(
                f"{name}: счётчик страниц уменьшился "
                f"{int(prev['page_count'])} → {snap.page_count}"
            ),
        )

    _supply_events(conn, settings, printer_id, snap, name)
    _alert_events(conn, printer_id, snap, name)


def _supply_events(
    conn: Any,
    settings: Settings,
    printer_id: int,
    snap: Snapshot,
    name: str,
) -> None:
    prev_map = _prev_supplies(
        conn.execute(
            "SELECT supplies_json FROM snapshots WHERE printer_id=? "
            "ORDER BY ts DESC, id DESC LIMIT 1 OFFSET 1",
            (printer_id,),
        ).fetchone()
    )
    active: set[str] = set()
    for supply in snap.supplies:
        band = _band(supply, settings)
        if band is None:
            continue
        key = f"supply:{printer_id}:{supply.idx}"
        prev_band = str(prev_map.get(supply.idx, {}).get("state") or "ok")
        # state в предыдущем снимке: ok/low/critical/unknown
        if prev_band not in ("ok", "low", "critical"):
            prev_band = "ok"
        label = _supply_label(supply)
        pct = supply.percent or 0.0
        details = f"{pct:.0f}%"
        if supply.level is not None and supply.max_capacity:
            details += f" ({supply.level}/{supply.max_capacity})"
        if band == "critical":
            active.add(f"{key}:critical")
            db.add_event(
                conn,
                printer_id=printer_id,
                type_="supply_critical",
                severity="critical",
                message=f"{name}: {label} — {details}, пора менять",
                dedup_key=f"{key}:critical",
                meta={"idx": supply.idx, "percent": supply.percent},
            )
            db.resolve_event(conn, f"{key}:low")
        elif band == "low":
            active.add(f"{key}:low")
            if prev_band != "low":
                db.add_event(
                    conn,
                    printer_id=printer_id,
                    type_="supply_low",
                    severity="warning",
                    message=f"{name}: {label} — {details}, скоро замена",
                    dedup_key=f"{key}:low",
                    meta={"idx": supply.idx, "percent": supply.percent},
                )
            db.resolve_event(conn, f"{key}:critical")
        else:
            db.resolve_event(conn, f"{key}:low")
            db.resolve_event(conn, f"{key}:critical")
    # Если картридж физически вынули/заменили и supply исчез из таблицы,
    # старые открытые события не должны висеть вечно.
    db.resolve_prefix(conn, f"supply:{printer_id}:", keep=active)

    # Резкий скачок уровня вверх = замена/заправка картриджа.
    for supply, prev_pct in detect_replacements(snap, prev_map, settings):
        register_replacement(
            conn, settings, printer_id, supply, prev_pct, snap.page_count, name
        )


def detect_replacements(
    snap: Snapshot, prev_map: dict[str, dict[str, Any]], settings: Settings
) -> list[tuple[Supply, float]]:
    """Расходники, чей уровень резко вырос с прошлого опроса."""
    found: list[tuple[Supply, float]] = []
    for supply in snap.supplies:
        if supply.kind not in WATCHED_KINDS or supply.percent is None:
            continue
        prev = prev_map.get(supply.idx)
        if not prev or prev.get("percent") is None:
            continue
        try:
            prev_pct = float(prev["percent"])
        except (TypeError, ValueError):
            continue
        if supply.percent - prev_pct >= settings.replace_jump:
            found.append((supply, prev_pct))
    return found


def register_replacement(
    conn: Any,
    settings: Settings,
    printer_id: int,
    supply: Supply,
    prev_pct: float,
    page_count: int | None,
    name: str,
    ts: str | None = None,
) -> bool:
    """Зафиксировать замену картриджа: закрыть старую установку, открыть новую.

    При settings.auto_stock списывает 1 шт. со склада модели (организациям,
    где картриджи заправляют, следует выключить PRINTERWATCH_AUTO_STOCK —
    тогда в событии будет только подсказка про /stock remove; см. issue #9).
    """
    color = supply.color or "black"
    model = (supply.description or "").strip()
    now = ts or db.utc_now_iso()
    stock_note = ""
    with conn:
        cur = conn.execute(
            "UPDATE installs SET removed_at=?, pages_at_remove=? "
            "WHERE printer_id=? AND color=? AND removed_at IS NULL",
            (now, page_count, printer_id, color),
        )
        closed = cur.rowcount
        cartridge_id = None
        if model:
            row = conn.execute(
                "SELECT id FROM cartridges WHERE model=? COLLATE NOCASE", (model,)
            ).fetchone()
            if row:
                cartridge_id = row["id"]
        install_cur = conn.execute(
            "INSERT INTO installs(printer_id, cartridge_id, model, color, "
            "installed_at, pages_at_install, notes) VALUES(?,?,?,?,?,?,?)",
            (
                printer_id,
                cartridge_id,
                model or "неизвестная модель",
                color,
                now,
                page_count,
                f"авто: уровень {prev_pct:.0f}% → {supply.percent:.0f}%",
            ),
        )
        install_id = int(install_cur.lastrowid or 0)
        if settings.auto_stock and cartridge_id is not None:
            changed = conn.execute(
                "UPDATE cartridges SET stock_qty=stock_qty-1, updated_at=? "
                "WHERE id=? AND stock_qty > 0",
                (now, cartridge_id),
            )
            if changed.rowcount:
                left = conn.execute(
                    "SELECT stock_qty FROM cartridges WHERE id=?", (cartridge_id,)
                ).fetchone()["stock_qty"]
                conn.execute(
                    "INSERT INTO stock_moves(cartridge_id, ts, qty, reason, "
                    "printer_id, install_id, note) VALUES(?, ?, -1, 'replace', ?, ?, ?)",
                    (
                        cartridge_id,
                        now,
                        printer_id,
                        install_id or None,
                        f"авто: замена в {name}",
                    ),
                )
                stock_note = f" Списано со склада, остаток {left} шт."
            else:
                stock_note = " На складе не было остатка — сверьте учёт."
    pages_text = page_count if page_count is not None else "—"
    if not settings.auto_stock:
        stock_note = f" Если взят со склада: /stock remove {model} 1" if model else ""
    db.add_event(
        conn,
        printer_id=printer_id,
        type_="cartridge_replaced",
        severity="info",
        message=(
            f"{name}: зафиксирована замена/заправка — {model or 'картридж'} "
            f"(уровень {prev_pct:.0f}% → {supply.percent:.0f}%), "
            f"базовый счётчик {pages_text} стр.{stock_note}"
        ),
        meta={"model": model, "prev_percent": prev_pct, "percent": supply.percent},
    )
    return bool(closed)


def _alert_events(conn: Any, printer_id: int, snap: Snapshot, name: str) -> None:
    active: set[str] = set()
    has_supply_alert = any(
        db.get_open_event(conn, f"supply:{printer_id}:{s.idx}:low")
        or db.get_open_event(conn, f"supply:{printer_id}:{s.idx}:critical")
        for s in snap.supplies
        if s.percent is not None
    )
    for alert in snap.alerts:
        # Низкий тонер уже покрыт порогами по уровню; не дублируем.
        if alert.code in (1101, 1104) and has_supply_alert:
            continue
        key = f"alert:{printer_id}:{alert.code}"
        active.add(key)
        db.add_event(
            conn,
            printer_id=printer_id,
            type_=alert.name,
            severity=alert.severity,
            message=f"{name}: {alert.message}",
            dedup_key=key,
            meta={"code": alert.code, "idx": alert.idx},
        )
    # Снимаем события, которых больше нет в таблице алертов принтера.
    db.resolve_prefix(conn, f"alert:{printer_id}:", keep=active)
