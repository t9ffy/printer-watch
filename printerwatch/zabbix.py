"""Отправка метрик принтеров в Zabbix через trapper (протокол zabbix-sender)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import Iterable
from typing import Any

from . import db
from .config import Settings

log = logging.getLogger(__name__)

PROTOCOL = b"ZBXD\x01"
DEFAULT_PORT = 10051

WATCHED_KINDS = ("toner", "ink", "drum", "developer")
SUMMARY_HOST = "printerwatch"

# Числовой статус printerwatch.status для Zabbix.
STATUS_OFFLINE = 0
STATUS_OK = 1
STATUS_PRINTING = 2
STATUS_WARNING = 3
STATUS_ERROR = 4
STATUS_MEANING = {
    STATUS_OFFLINE: "недоступен",
    STATUS_OK: "в норме",
    STATUS_PRINTING: "печать",
    STATUS_WARNING: "предупреждение/нет SNMP",
    STATUS_ERROR: "ошибка",
}

_USB_ERROR_WORDS = (
    "ошибка",
    "замят",
    "нет бумаги",
    "проблема",
    "переполнен",
    "ручная подача",
    "недоступен",
)
_USB_WARN_WORDS = ("мало тонера", "нет тонера", "приостановлена", "автоном", "состояние:")
_USB_PRINT_WORDS = ("печать", "занят", "обработка", "прогрев")


class ZabbixSendError(RuntimeError):
    pass


def parse_target(server: str) -> tuple[str, int]:
    if not server:
        raise ZabbixSendError("PRINTERWATCH_ZABBIX не задан")
    host, _, port = server.partition(":")
    try:
        return host.strip(), int(port or DEFAULT_PORT)
    except ValueError as exc:
        raise ZabbixSendError(f"Некорректный PRINTERWATCH_ZABBIX: {server}") from exc


def build_request(items: list[dict[str, Any]]) -> bytes:
    """Кадр протокола: 'ZBXD\\x01' + длина (8 байт LE) + JSON."""
    payload = json.dumps(
        {"request": "sender data", "data": items}, separators=(",", ":")
    ).encode("utf-8")
    return PROTOCOL + len(payload).to_bytes(8, "little") + payload


def parse_response(data: bytes) -> dict[str, Any]:
    if len(data) < 13 or data[:5] != PROTOCOL:
        raise ZabbixSendError("Некорректный ответ Zabbix trapper")
    length = int.from_bytes(data[5:13], "little")
    body = data[13 : 13 + length]
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise ZabbixSendError(f"Некорректный JSON в ответе: {exc}") from exc


def send_items(server: str, items: list[dict[str, Any]], timeout: float = 4.0) -> str:
    """Отправить метрики (блокирующий TCP) — вызывать через asyncio.to_thread."""
    if not items:
        return "processed: 0"
    host, port = parse_target(server)
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.sendall(build_request(items))
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
            if len(data) >= 13:
                expected = 13 + int.from_bytes(data[5:13], "little")
                if len(data) >= expected:
                    break
    finally:
        sock.close()
    result = parse_response(data)
    if result.get("response") != "success":
        raise ZabbixSendError(str(result))
    return str(result.get("info", ""))


def normalize_toner_color(color: str | None, single_main: bool) -> str:
    """Цвет ключа toner[...]: пустой цвет у одиночного тонера = black."""
    value = (color or "").strip().lower()
    if value:
        return value
    return "black" if single_main else "unknown"


def toner_metrics(supplies: Iterable[Any]) -> dict[str, float]:
    """Проценты по расходникам: {цвет: процент} для watched-видов."""
    rows = [s for s in supplies if s["kind"] in WATCHED_KINDS and s["percent"] is not None]
    main = [s for s in rows if s["kind"] in ("toner", "ink")]
    result: dict[str, float] = {}
    for row in rows:
        color = normalize_toner_color(row["color"], len(main) <= 1)
        result[color] = float(row["percent"])
    return result


def _json_list(value: str | None) -> list[Any]:
    try:
        data = json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return data if isinstance(data, list) else []


def snapshot_status_code(
    *, is_usb: bool, online: bool, snmp_ok: bool, status: str, alerts: list[Any]
) -> int:
    """Свести состояние принтера к числовому коду printerwatch.status."""
    if not online:
        return STATUS_OFFLINE
    if is_usb:
        text = (status or "").strip().lower()
        if any(word in text for word in _USB_ERROR_WORDS):
            return STATUS_ERROR
        if any(word in text for word in _USB_WARN_WORDS):
            return STATUS_WARNING
        if any(word in text for word in _USB_PRINT_WORDS):
            return STATUS_PRINTING
        return STATUS_OK
    if not snmp_ok:
        return STATUS_WARNING
    severities = {str(a.get("severity")) for a in alerts if isinstance(a, dict)}
    if "critical" in severities:
        return STATUS_ERROR
    if "warning" in severities or status == "Предупреждение":
        return STATUS_WARNING
    if status == "Печать":
        return STATUS_PRINTING
    return STATUS_OK


def _unix_ts(value: str | None) -> int | None:
    parsed = db.parse_iso(value)
    return int(parsed.timestamp()) if parsed else None


def printer_metrics(
    printer: Any,
    snap: Any,
    supplies: list[Any],
    settings: Settings,
) -> list[tuple[str, str, str]]:
    """Метрики одного принтера: список (host, key, value)."""
    if snap is None:
        return []
    host = str(printer["ip"])
    is_usb = printer["connection"] == "usb"
    online = bool(snap["online"]) and (is_usb or bool(snap["snmp_ok"]))
    alerts = _json_list(snap["alerts_json"])
    status_code = snapshot_status_code(
        is_usb=is_usb,
        online=bool(snap["online"]),
        snmp_ok=bool(snap["snmp_ok"]),
        status=str(snap["status"] or ""),
        alerts=alerts,
    )
    metrics: list[tuple[str, str, str]] = [
        (host, "printerwatch.online", "1" if online else "0"),
        (host, "printerwatch.status", str(status_code)),
    ]
    if snap["page_count"] is not None:
        metrics.append((host, "printerwatch.pages", str(int(snap["page_count"]))))
    if not is_usb:
        if snap["sys_uptime"] is not None:
            # sysUpTime — сотые доли секунды (RFC 3805/1213).
            uptime = max(0, int(snap["sys_uptime"]) // 100)
            metrics.append((host, "printerwatch.uptime", str(uptime)))
        metrics.append((host, "printerwatch.alerts", str(len(alerts))))
    ts = _unix_ts(snap["ts"])
    if ts is not None:
        metrics.append((host, "printerwatch.last_poll", str(ts)))
    toners = toner_metrics(supplies)
    for color, percent in sorted(toners.items()):
        metrics.append((host, f"printerwatch.toner[{color}]", str(percent)))
    if toners:
        low = 1 if any(p <= settings.low_warn for p in toners.values()) else 0
        metrics.append((host, "printerwatch.supply_low", str(low)))
    return metrics


def summary_metrics(conn: Any, settings: Settings) -> list[tuple[str, str, str]]:
    """Сводные метрики на хост SUMMARY_HOST."""
    printers = db.list_printers(conn)
    latest = db.latest_snapshots(conn)
    network_ids = {
        int(p["id"]) for p in printers if p["connection"] != "usb"
    }
    online = sum(
        1
        for pid, snap in latest.items()
        if pid in network_ids and snap["online"] and snap["snmp_ok"]
    )
    low_supplies = conn.execute(
        "SELECT COUNT(*) AS c FROM supplies_current "
        "WHERE percent IS NOT NULL AND percent <= ? "
        "AND kind IN ('toner','ink','drum','developer')",
        (settings.low_warn,),
    ).fetchone()["c"]
    events_open = db.count_open_events(conn)
    stock_low = conn.execute(
        "SELECT COUNT(*) AS c FROM cartridges WHERE min_stock > 0 AND stock_qty <= min_stock"
    ).fetchone()["c"]
    return [
        (SUMMARY_HOST, "printerwatch.printers_total", str(len(printers))),
        (SUMMARY_HOST, "printerwatch.printers_online", str(online)),
        (SUMMARY_HOST, "printerwatch.low_supplies", str(int(low_supplies))),
        (SUMMARY_HOST, "printerwatch.events_open", str(int(events_open))),
        (SUMMARY_HOST, "printerwatch.stock_low", str(int(stock_low))),
    ]


def build_items(conn: Any, settings: Settings) -> list[dict[str, Any]]:
    """Собрать все метрики (принтеры + сводка) из текущего состояния БД."""
    printers = db.list_printers(conn)
    latest = db.latest_snapshots(conn)
    rows: list[tuple[str, str, str]] = []
    for printer in printers:
        pid = int(printer["id"])
        rows.extend(
            printer_metrics(
                printer,
                latest.get(pid),
                db.current_supplies(conn, pid),
                settings,
            )
        )
    rows.extend(summary_metrics(conn, settings))
    return [
        {"host": host, "key": key, "value": value} for host, key, value in rows
    ]


def collect_items(settings: Settings) -> list[dict[str, Any]]:
    with db.session(settings) as conn:
        return build_items(conn, settings)


def push_status_blocking(settings: Settings) -> None:
    """Синхронная отправка (для HTTP-потока веб-сервера)."""
    if not settings.zabbix_server:
        return
    try:
        items = collect_items(settings)
        if not items:
            return
        info = send_items(settings.zabbix_server, items)
        log.info("Zabbix: отправлено %s метрик (%s)", len(items), info)
    except Exception as exc:  # noqa: BLE001 — Zabbix недоступен не должен ронять сервис
        log.warning("Zabbix: не удалось отправить метрики: %s", exc)


async def push_status(settings: Settings) -> None:
    """Асинхронная отправка после опроса/приёма данных."""
    if not settings.zabbix_server:
        return
    try:
        items = await asyncio.to_thread(collect_items, settings)
        if not items:
            return
        info = await asyncio.to_thread(send_items, settings.zabbix_server, items)
        log.info("Zabbix: отправлено %s метрик (%s)", len(items), info)
    except Exception as exc:  # noqa: BLE001 — Zabbix недоступен не должен ронять опрос
        log.warning("Zabbix: не удалось отправить метрики: %s", exc)
