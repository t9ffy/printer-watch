"""Отправка метрик принтеров в Zabbix через trapper (протокол zabbix-sender)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from typing import Any

from .config import Settings
from .snmp import Snapshot

log = logging.getLogger(__name__)

PROTOCOL = b"ZBXD\x01"
DEFAULT_PORT = 10051

WATCHED_KINDS = ("toner", "ink", "drum", "developer")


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


def items_from_snapshots(
    snapshots: list[Snapshot], settings: Settings
) -> list[dict[str, Any]]:
    """Метрики из результатов опроса: онлайн, счётчик, тонер по цветам."""
    metrics: dict[tuple[str, str], str] = {}
    for snap in snapshots:
        host = snap.ip
        online = 1 if (snap.online and snap.snmp_ok) else 0
        metrics[(host, "printerwatch.online")] = str(online)
        if snap.page_count is not None:
            metrics[(host, "printerwatch.pages")] = str(snap.page_count)
        low = 0
        for supply in snap.supplies:
            if supply.percent is None or supply.kind not in WATCHED_KINDS:
                continue
            color = supply.color or "unknown"
            metrics[(host, f"printerwatch.toner[{color}]")] = str(supply.percent)
            if supply.percent <= settings.low_warn:
                low = 1
        if any(
            s.percent is not None and s.kind in WATCHED_KINDS for s in snap.supplies
        ):
            metrics[(host, "printerwatch.supply_low")] = str(low)
    return [
        {"host": host, "key": key, "value": value}
        for (host, key), value in metrics.items()
    ]


async def push_snapshots(settings: Settings, snapshots: list[Snapshot]) -> None:
    """Отправить результаты опроса в Zabbix (если PRINTERWATCH_ZABBIX задан)."""
    if not settings.zabbix_server:
        return
    items = items_from_snapshots(snapshots, settings)
    if not items:
        return
    try:
        info = await asyncio.to_thread(send_items, settings.zabbix_server, items)
        log.info("Zabbix: отправлено %s метрик (%s)", len(items), info)
    except Exception as exc:  # noqa: BLE001 — Zabbix недоступен не должен ронять опрос
        log.warning("Zabbix: не удалось отправить метрики: %s", exc)
