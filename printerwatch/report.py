"""Отчёты и текстовое представление данных (CLI и Telegram)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from . import db, inventory
from .config import Settings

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
COLOR_ICON = {
    "black": "⚫",
    "cyan": "🔵",
    "magenta": "🟣",
    "yellow": "🟡",
    "drum": "🥁",
    "waste": "🗑",
}


def fmt_ts(settings: Settings, value: str | None) -> str:
    parsed = db.parse_iso(value)
    if not parsed:
        return "—"
    return parsed.astimezone(settings.tz).strftime("%d.%m %H:%M")


COLOR_HINTS = {
    "black": ("черн", "чёрн", "black"),
    "cyan": ("голуб", "cyan", "синий"),
    "magenta": ("пурпур", "magenta", "красн"),
    "yellow": ("жёлт", "желт", "yellow"),
}


def supply_label(row: Any) -> str:
    kind = {
        "toner": "Тонер",
        "ink": "Чернила",
        "drum": "Барабан",
        "developer": "Девелопер",
    }.get(row["kind"], row["kind"] or "Расходник")
    color = COLOR_RU.get(row["color"], row["color"])
    desc = (row["description"] or "").strip()
    show_color = color and not any(
        hint in desc.lower() for hint in COLOR_HINTS.get(row["color"], ())
    )
    label = f"{kind} {color}" if show_color else kind
    if desc:
        label += f" {desc}"
    return label


def supply_bar(percent: float | None, width: int = 10) -> str:
    if percent is None:
        return "—"
    filled = max(0, min(width, round(percent / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def status_rows(settings: Settings) -> list[dict[str, Any]]:
    with db.session(settings) as conn:
        printers = db.list_printers(conn)
        latest = db.latest_snapshots(conn)
        rows: list[dict[str, Any]] = []
        for printer in printers:
            snap = latest.get(int(printer["id"]))
            supplies = db.current_supplies(conn, int(printer["id"]))
            toner = [s for s in supplies if s["kind"] in ("toner", "ink")]
            low = min(
                (s["percent"] for s in toner if s["percent"] is not None), default=None
            )
            estimate = None
            if low is None:
                installs = inventory.printer_installs(conn, int(printer["id"]))
                values = [
                    item["percent_remaining"]
                    for item in installs
                    if item.get("percent_remaining") is not None
                ]
                if values:
                    estimate = min(values)
            rows.append(
                {
                    "printer": dict(printer),
                    "snapshot": dict(snap) if snap else None,
                    "supplies": [dict(s) for s in supplies],
                    "min_toner": low if low is not None else estimate,
                    "min_toner_estimate": low is None and estimate is not None,
                    "connection": printer["connection"],
                }
            )
        return rows


def summary(settings: Settings) -> dict[str, Any]:
    with db.session(settings) as conn:
        printers = db.list_printers(conn)
        latest = db.latest_snapshots(conn)
        network_ids = {int(p["id"]) for p in printers if p["connection"] != "usb"}
        online = sum(
            1
            for pid, snap in latest.items()
            if pid in network_ids and snap["online"] and snap["snmp_ok"]
        )
        low = conn.execute(
            "SELECT COUNT(*) AS c FROM supplies_current "
            "WHERE percent IS NOT NULL AND percent <= ? "
            "AND kind IN ('toner','ink','drum','developer')",
            (settings.low_warn,),
        ).fetchone()["c"]
        events = db.count_open_events(conn)
        stock_low = conn.execute(
            "SELECT COUNT(*) AS c FROM cartridges WHERE min_stock > 0 AND stock_qty <= min_stock"
        ).fetchone()["c"]
        last_ts = max((s["ts"] for s in latest.values()), default=None)
    total = len(printers)
    return {
        "total": total,
        "network_total": len(network_ids),
        "usb_total": total - len(network_ids),
        "online": online,
        "low_supplies": int(low),
        "open_events": int(events),
        "stock_low": int(stock_low),
        "last_poll": last_ts,
    }


def status_text(settings: Settings) -> str:
    rows = status_rows(settings)
    if not rows:
        return "Принтеры не добавлены. Запустите: printerwatch discover --subnet 10.1.1.0/24 --add"
    lines = [
        f"{'Адрес':<12} {'Имя':<24} {'Статус':<18} {'Страниц':>8}  Тонер",
        "-" * 82,
    ]
    for item in rows:
        printer = item["printer"]
        snap = item["snapshot"]
        usb = printer["connection"] == "usb"
        if snap:
            status = snap["status"]
        elif usb:
            status = "USB (вручную)"
        else:
            status = "нет данных"
        pages = (snap or {}).get("page_count")
        toner = item["min_toner"]
        toner_text = f"{toner:.0f}%" if toner is not None else "—"
        if item.get("min_toner_estimate"):
            toner_text = "~" + toner_text
        if toner is not None and toner <= settings.low_crit:
            toner_text = "❗" + toner_text
        elif toner is not None and toner <= settings.low_warn:
            toner_text = "⚠" + toner_text
        address = "USB" if usb else printer["ip"]
        lines.append(
            f"{address:<12} {printer['name'][:24]:<24} {status[:18]:<18} "
            f"{(pages if pages is not None else '—'):>8}  {toner_text}"
        )
    counts = summary(settings)
    lines.append("")
    lines.append(
        f"Сеть: {counts['online']}/{counts['network_total']} онлайн · "
        f"USB: {counts['usb_total']} · "
        f"низких расходников: {counts['low_supplies']} · "
        f"открытых событий: {counts['open_events']} · "
        f"последний опрос: {fmt_ts(settings, counts['last_poll'])}"
    )
    return "\n".join(lines)


def printer_detail(settings: Settings, ref: str) -> str:
    with db.session(settings) as conn:
        printer = db.get_printer(conn, ref)
        if not printer:
            return f"Принтер «{ref}» не найден"
        snap = db.latest_snapshot(conn, int(printer["id"]))
        supplies = db.current_supplies(conn, int(printer["id"]))
        installs = inventory.printer_installs(conn, int(printer["id"]), open_only=True)
        events = db.list_events(
            conn, limit=5, only_open=True, printer_id=int(printer["id"])
        )
    connection = "USB (учёт вручную)" if printer["connection"] == "usb" else "Сеть"
    lines = [
        f"{printer['name']} ({printer['ip'] if printer['connection'] != 'usb' else 'USB'})",
        f"Модель: {printer['model'] or '—'}",
        f"Серийный: {printer['serial'] or '—'}",
        f"Место: {printer['location'] or '—'}",
        f"Подключение: {connection}",
        *([f"Заметка: {printer['notes']}"] if printer["notes"] else []),
        f"Статус: {(snap['status'] if snap else ('USB (вручную)' if printer['connection'] == 'usb' else 'нет данных'))}",
        f"Страниц: {snap['page_count'] if snap and snap['page_count'] is not None else '—'}",
        f"Последний опрос: {fmt_ts(settings, snap['ts'] if snap else None)}",
    ]
    if db.is_muted(printer):
        lines.append(
            f"Уведомления отключены до: {fmt_ts(settings, printer['muted_until'])}"
        )
    if supplies:
        lines.append("\nРасходники:")
        for supply in supplies:
            if supply["kind"] == "waste" and supply["percent"] is None:
                lines.append(f"  • {supply_label(supply)} — ok/не измеряется")
                continue
            pct = supply["percent"]
            pct_text = f"{pct:.0f}%" if pct is not None else "уровень не отдаётся"
            level_text = ""
            if supply["level"] is not None and supply["max_capacity"]:
                level_text = f" ({supply['level']}/{supply['max_capacity']})"
            lines.append(
                f"  {COLOR_ICON.get(supply['color'], '•')} {supply_label(supply)}: "
                f"{pct_text}{level_text} {supply_bar(pct)}"
            )
    if installs:
        lines.append("\nУстановленные картриджи:")
        for inst in installs:
            used = inst.get("pages_used")
            remaining = inst.get("pages_remaining")
            percent = inst.get("percent_remaining")
            details = []
            if used is not None:
                details.append(f"использовано {used} стр.")
            if remaining is not None:
                details.append(f"остаток ~{remaining} стр.")
            elif percent is not None:
                details.append(f"остаток {percent:.0f}%")
            lines.append(
                f"  • {inst['model']} ({COLOR_RU.get(inst['color'], inst['color'])}) "
                f"с {fmt_ts(settings, inst['installed_at'])}"
                + (f"; {'; '.join(details)}" if details else "")
            )
    if events:
        lines.append("\nОткрытые события:")
        for event in events:
            lines.append(f"  • {event['message']}")
    return "\n".join(lines)


def page_deltas(
    conn: sqlite3.Connection, since: datetime, until: datetime | None = None
) -> dict[int, dict[str, int | None]]:
    since_iso = since.astimezone(UTC).isoformat(timespec="seconds")
    rows = db.snapshots_since(conn, since_iso)
    until_iso = until.astimezone(UTC).isoformat(timespec="seconds") if until else None
    result: dict[int, dict[str, int | None]] = {}
    for row in rows:
        if until_iso and row["ts"] > until_iso:
            continue
        pid = int(row["printer_id"])
        page = int(row["page_count"])
        item = result.setdefault(pid, {"pages": 0, "first": page, "last": page})
        first = item["first"]
        last = item["last"]
        if last is not None:
            delta = page - int(last)
            if 0 < delta < 100_000:
                item["pages"] = int(item["pages"] or 0) + delta
        item["last"] = page
        if first is None:
            item["first"] = page
    return result


def report_text(settings: Settings, days: int = 7) -> str:
    now = settings.local_now()
    since = now - timedelta(days=days)
    with db.session(settings) as conn:
        printers = {int(p["id"]): p for p in db.list_printers(conn)}
        deltas = page_deltas(conn, since, now)
        supplies_low = conn.execute(
            "SELECT s.*, p.name AS printer_name, p.ip AS printer_ip FROM supplies_current s "
            "JOIN printers p ON p.id=s.printer_id "
            "WHERE s.percent IS NOT NULL AND s.percent <= ? "
            "AND s.kind IN ('toner','ink','drum','developer') ORDER BY s.percent",
            (settings.low_warn,),
        ).fetchall()
    lines = [f"Отчёт за {days} дн. (с {since.strftime('%d.%m.%Y %H:%M')})", ""]
    total = 0
    lines.append(f"{'Принтер':<28} {'Страниц':>8}  Средн./день")
    lines.append("-" * 52)
    for pid, printer in printers.items():
        pages = int((deltas.get(pid) or {}).get("pages") or 0)
        total += pages
        lines.append(
            f"{printer['name'][:28]:<28} {pages:>8}  {pages / max(1, days):>8.0f}"
        )
    lines.append("-" * 52)
    lines.append(f"{'Итого':<28} {total:>8}  {total / max(1, days):>9.0f}")
    lines.append("")
    if supplies_low:
        lines.append("Низкие расходники:")
        for row in supplies_low:
            lines.append(
                f"  • {row['printer_name']} ({row['printer_ip']}): "
                f"{supply_label(row)} — {row['percent']:.0f}%"
            )
    else:
        lines.append("Низких расходников нет.")
    return "\n".join(lines)


def stock_text(settings: Settings) -> str:
    with db.session(settings) as conn:
        items = inventory.stock_report(conn)
    if not items:
        return "Каталог пуст. Добавьте: printerwatch stock add TK-1150 1"
    lines = ["Склад картриджей:", ""]
    lines.append(
        f"{'Модель':<20} {'Цвет':<10} {'Остаток':>7} {'Мин':>4} {'Установлено':>12}"
    )
    lines.append("-" * 60)
    for item in items:
        mark = (
            " ⚠"
            if item["min_stock"] > 0 and item["stock_qty"] <= item["min_stock"]
            else ""
        )
        lines.append(
            f"{item['model'][:20]:<20} {COLOR_RU.get(item['color'], item['color']):<10} "
            f"{item['stock_qty']:>7} {item['min_stock']:>4} "
            f"{item['installed']:>12}{mark}"
        )
    return "\n".join(lines)


def low_supplies_text(settings: Settings, limit: int = 15) -> str:
    with db.session(settings) as conn:
        rows = conn.execute(
            "SELECT s.*, p.name AS printer_name, p.ip AS printer_ip FROM supplies_current s "
            "JOIN printers p ON p.id=s.printer_id "
            "WHERE s.percent IS NOT NULL AND s.percent <= ? "
            "AND s.kind IN ('toner','ink','drum','developer') "
            "ORDER BY s.percent LIMIT ?",
            (settings.low_warn, limit),
        ).fetchall()
        lines = [f"Расходники ниже {settings.low_warn:.0f}%:"]
        for row in rows:
            mark = "❗" if row["percent"] <= settings.low_crit else "⚠"
            lines.append(
                f"{mark} {row['printer_name']} ({row['printer_ip']}): "
                f"{supply_label(row)} — {row['percent']:.0f}%"
            )
        # Для принтеров без SNMP-уровня (USB, часть HP) — оценка по счётчику.
        for printer in db.list_printers(conn):
            supplies = db.current_supplies(conn, int(printer["id"]))
            if any(
                s["kind"] in ("toner", "ink") and s["percent"] is not None
                for s in supplies
            ):
                continue
            for item in inventory.printer_installs(conn, int(printer["id"])):
                pct = item.get("percent_remaining")
                if pct is None or pct > settings.low_warn:
                    continue
                mark = "❗" if pct <= settings.low_crit else "⚠"
                address = "USB" if printer["connection"] == "usb" else printer["ip"]
                lines.append(
                    f"{mark} {printer['name']} ({address}): {item['model']} — "
                    f"~{pct:.0f}% (оценка)"
                )
    if len(lines) == 1:
        return f"Расходников ниже {settings.low_warn:.0f}% нет."
    return "\n".join(lines)


def events_text(settings: Settings, *, only_open: bool = False, limit: int = 15) -> str:
    with db.session(settings) as conn:
        events = db.list_events(conn, limit=limit, only_open=only_open)
    if not events:
        return "Событий нет."
    icon = {"critical": "🔴", "warning": "🟠", "info": "🔵"}
    lines = []
    for event in events:
        state = "открыто" if not event["resolved_at"] else "закрыто"
        lines.append(
            f"{icon.get(event['severity'], '•')} {fmt_ts(settings, event['ts'])} "
            f"[{state}] {event['message']}"
        )
    return "\n".join(lines)


def stock_low_text(settings: Settings) -> str:
    with db.session(settings) as conn:
        rows = conn.execute(
            "SELECT * FROM cartridges WHERE min_stock > 0 AND stock_qty <= min_stock "
            "ORDER BY model"
        ).fetchall()
    if not rows:
        return ""
    lines = ["Пора заказывать:"]
    for row in rows:
        lines.append(
            f"  • {row['model']}: остаток {row['stock_qty']}, минимум {row['min_stock']}"
        )
    return "\n".join(lines)
