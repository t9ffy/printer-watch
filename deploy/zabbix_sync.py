#!/usr/bin/env python3
"""Создать в Zabbix хосты/items/триггеры для сетевых принтеров printerwatch.

Читает сетевые принтеры и их расходники из БД printerwatch и создаёт
в Zabbix по хосту на IP: trapper-метрики printerwatch.* и триггеры
(офлайн, нет данных, мало тонера). USB-принтеры пропускаются.

Переменные окружения:
    ZABBIX_URL=http://127.0.0.1:8081/api_jsonrpc.php
    ZABBIX_USER=Admin
    ZABBIX_PASSWORD=...
    PRINTERWATCH_DB=...  (или обычный .env printerwatch)

Повторный запуск безопасен: существующие хосты пропускаются.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printerwatch import db
from printerwatch.config import Settings

ZABBIX_URL = os.environ.get("ZABBIX_URL", "http://127.0.0.1:8081/api_jsonrpc.php")
ZABBIX_USER = os.environ.get("ZABBIX_USER", "Admin")
ZABBIX_PASSWORD = os.environ.get("ZABBIX_PASSWORD", "")

WATCHED_KINDS = ("toner", "ink", "drum", "developer")


def call(method: str, params: dict, auth: str | None = None):
    data = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
    if auth:
        data["auth"] = auth
    request = urllib.request.Request(
        ZABBIX_URL, json.dumps(data).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read())
    if "error" in payload:
        raise RuntimeError(f"{method}: {payload['error']}")
    return payload["result"]


def ensure_group(token: str, name: str) -> str:
    groups = call(
        "hostgroup.get", {"output": ["groupid"], "filter": {"name": [name]}}, token
    )
    if groups:
        return groups[0]["groupid"]
    return call("hostgroup.create", {"name": name}, token)["groupids"][0]


def main() -> None:
    if not ZABBIX_PASSWORD:
        sys.exit("Задайте ZABBIX_PASSWORD")
    settings = Settings.from_env()
    token = call("user.login", {"username": ZABBIX_USER, "password": ZABBIX_PASSWORD})
    groupid = ensure_group(token, "Printers")
    print(f"группа Printers: {groupid}")

    with db.session(settings) as conn:
        printers = [p for p in db.list_printers(conn) if p["connection"] != "usb"]
        colors_by_ip: dict[str, list[str]] = {}
        for printer in printers:
            supplies = db.current_supplies(conn, int(printer["id"]))
            colors_by_ip[printer["ip"]] = sorted(
                {
                    s["color"] or "unknown"
                    for s in supplies
                    if s["percent"] is not None and s["kind"] in WATCHED_KINDS
                }
            )

    existing = {h["host"] for h in call("host.get", {"output": ["host"]}, token)}

    for printer in printers:
        ip = printer["ip"]
        if ip in existing:
            print(f"{ip}: уже есть, пропускаю")
            continue
        colors = colors_by_ip[ip]
        hostid = call(
            "host.create",
            {
                "host": ip,
                "name": printer["name"],
                "groups": [{"groupid": groupid}],
                "tags": [{"tag": "managed-by", "value": "printerwatch"}],
            },
            token,
        )["hostids"][0]

        items = [
            {
                "hostid": hostid,
                "name": "Принтер онлайн",
                "key_": "printerwatch.online",
                "type": 2,
                "value_type": 3,
                "history": "90d",
                "trends": "365d",
            },
            {
                "hostid": hostid,
                "name": "Страниц всего",
                "key_": "printerwatch.pages",
                "type": 2,
                "value_type": 3,
                "history": "90d",
                "trends": "365d",
            },
            {
                "hostid": hostid,
                "name": "Мало расходников",
                "key_": "printerwatch.supply_low",
                "type": 2,
                "value_type": 3,
                "history": "90d",
                "trends": "365d",
            },
        ]
        for color in colors:
            items.append(
                {
                    "hostid": hostid,
                    "name": f"Уровень: {color}",
                    "key_": f"printerwatch.toner[{color}]",
                    "type": 2,
                    "value_type": 0,
                    "units": "%",
                    "history": "90d",
                    "trends": "365d",
                }
            )
        call("item.create", items, token)

        triggers = [
            {
                "description": f"Принтер {ip} офлайн",
                "expression": f"last(/{ip}/printerwatch.online)=0",
                "priority": 3,
            },
            {
                "description": f"Нет данных от {ip} 20 минут",
                "expression": f"nodata(/{ip}/printerwatch.online,20m)=1",
                "priority": 2,
            },
        ]
        for color in colors:
            triggers.append(
                {
                    "description": f"Расходник {color} на {ip} заканчивается",
                    "expression": f"last(/{ip}/printerwatch.toner[{color}])<15",
                    "priority": 2,
                }
            )
            triggers.append(
                {
                    "description": f"Расходник {color} на {ip} критичен",
                    "expression": f"last(/{ip}/printerwatch.toner[{color}])<5",
                    "priority": 4,
                }
            )
        call("trigger.create", triggers, token)
        print(
            f"{ip}: хост {printer['name']} + {len(items)} items "
            f"+ {len(triggers)} триггеров (цвета: {', '.join(colors) or '—'})"
        )

    print("готово")


if __name__ == "__main__":
    main()
