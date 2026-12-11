"""Поиск принтеров в подсети по SNMP."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from typing import Any

from . import db
from .config import Settings
from .snmp import SnmpClient

PRINTER_HINTS = (
    "printer",
    "laserjet",
    "ecosys",
    "kyocera",
    "xerox",
    "brother",
    "canon",
    "ricoh",
    "epson",
    "konica",
    "minolta",
    "mfp",
    "multifunction",
)


def slug_model(model: str, ip: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")
    if not slug:
        slug = "printer"
    return f"{slug[:28]}-{ip.rsplit('.', 1)[-1]}"


async def scan_subnet(
    settings: Settings, subnet: str, *, concurrency: int = 64
) -> list[dict[str, Any]]:
    network = ipaddress.ip_network(subnet, strict=False)
    if network.num_addresses > 4096:
        raise ValueError("Слишком большая подсеть (максимум /20)")
    hosts = [str(host) for host in network.hosts()]
    client = SnmpClient(settings)
    sem = asyncio.Semaphore(concurrency)
    found: list[dict[str, Any]] = []

    async def probe(ip: str) -> None:
        async with sem:
            data = await client.get_probe(ip, settings.snmp_community)
        if not data:
            return
        descr = data.get("sys_descr", "")
        model = data.get("model", "")
        is_printer = bool(data.get("page_count") is not None or model)
        if not is_printer and any(hint in descr.lower() for hint in PRINTER_HINTS):
            is_printer = True
        found.append(
            {
                "ip": ip,
                "model": model,
                "serial": data.get("serial", ""),
                "sys_name": data.get("sys_name", ""),
                "sys_descr": descr,
                "is_printer": is_printer,
            }
        )

    await asyncio.gather(*(probe(host) for host in hosts))
    found.sort(key=lambda item: ipaddress.ip_address(item["ip"]))
    return found


def add_found(settings: Settings, found: list[dict[str, Any]]) -> int:
    added = 0
    with db.session(settings) as conn:
        for item in found:
            if not item["is_printer"]:
                continue
            name = slug_model(item["model"], item["ip"])
            db.upsert_printer(
                conn,
                ip=item["ip"],
                name=name,
                model=item["model"],
                serial=item["serial"],
                community=settings.snmp_community,
            )
            added += 1
    return added


def format_found(found: list[dict[str, Any]]) -> str:
    lines = [
        f"{'IP':<14} {'Тип':<8} {'Модель':<34} {'Серийный':<14} Имя",
        "-" * 100,
    ]
    for item in found:
        kind = "принтер" if item["is_printer"] else "не принтер"
        lines.append(
            f"{item['ip']:<14} {kind:<8} {item['model'][:34]:<34} "
            f"{item['serial'][:14]:<14} {item['sys_name'][:24]}"
        )
    return "\n".join(lines)


def yaml_snippet(found: list[dict[str, Any]]) -> str:
    lines = ["printers:"]
    for item in found:
        if not item["is_printer"]:
            continue
        name = slug_model(item["model"], item["ip"])
        lines.extend(
            [
                f"  - ip: {item['ip']}",
                f"    name: {name}",
                f"    model: {item['model']}",
                '    location: ""',
            ]
        )
    return "\n".join(lines)
