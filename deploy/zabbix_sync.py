#!/usr/bin/env python3
"""Идемпотентно синхронизировать Zabbix с printerwatch.

Читает принтеры и расходники из БД printerwatch и приводит Zabbix к
целевому виду: группа Printers, хосты всех принтеров (сеть + USB),
сводный хост `printerwatch`, trapper-items и триггеры.

Повторный запуск безопасен: недостающие items/триггеры создаются,
изменившиеся обновляются, устаревшие (например старый toner[unknown])
удаляются. Скрипт можно запускать по таймеру.

Переменные окружения (или /etc/printerwatch/*.env на VM):
    ZABBIX_URL=http://127.0.0.1:8081/api_jsonrpc.php
    ZABBIX_USER=Admin
    ZABBIX_PASSWORD=...
    PRINTERWATCH_DB=/var/lib/printerwatch/printerwatch.db
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printerwatch import db, zabbix  # noqa: E402
from printerwatch.config import Settings, load_dotenv  # noqa: E402

CONF_DIR = Path("/etc/printerwatch")
for env_file in (CONF_DIR / "printerwatch.env", CONF_DIR / "zabbix.env"):
    load_dotenv(env_file)

ZABBIX_URL = os.environ.get("ZABBIX_URL", "http://127.0.0.1:8081/api_jsonrpc.php")
ZABBIX_USER = os.environ.get("ZABBIX_USER", "Admin")
ZABBIX_PASSWORD = os.environ.get("ZABBIX_PASSWORD", "")

COLOR_LABELS = {
    "black": "чёрный",
    "cyan": "голубой",
    "magenta": "пурпурный",
    "yellow": "жёлтый",
    "drum": "барабан",
    "developer": "девелопер",
    "unknown": "расходник",
}

COMMON_HISTORY = "90d"
COMMON_TRENDS = "365d"


def call(method: str, params: dict, auth: str | None = None) -> Any:
    data: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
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


def ensure_host(
    token: str,
    groupid: str,
    existing: dict[str, dict[str, Any]],
    *,
    host: str,
    name: str,
    description: str,
    tags: list[dict[str, str]],
) -> tuple[str, bool]:
    """Вернуть (hostid, создан_ли)."""
    if host in existing:
        hostid = existing[host]["hostid"]
        if existing[host].get("name") != name:
            call("host.update", {"hostid": hostid, "name": name}, token)
        return hostid, False
    result = call(
        "host.create",
        {
            "host": host,
            "name": name,
            "description": description,
            "groups": [{"groupid": groupid}],
            "tags": tags,
        },
        token,
    )
    hostid = result["hostids"][0]
    existing[host] = {"hostid": hostid, "name": name}
    return hostid, True


def trapper_item(
    hostid: str,
    key: str,
    name: str,
    *,
    value_type: int = 3,
    units: str = "",
) -> dict[str, Any]:
    return {
        "hostid": hostid,
        "name": name,
        "key_": key,
        "type": 2,  # Zabbix trapper
        "value_type": value_type,
        "units": units,
        "history": COMMON_HISTORY,
        "trends": COMMON_TRENDS,
    }


def printer_item_defs(
    hostid: str, connection: str, colors: list[str]
) -> dict[str, dict[str, Any]]:
    items = {
        "printerwatch.online": trapper_item(hostid, "printerwatch.online", "Принтер онлайн"),
        "printerwatch.status": trapper_item(
            hostid,
            "printerwatch.status",
            "Статус (0 офлайн, 1 норма, 2 печать, 3 предупреждение, 4 ошибка)",
        ),
        "printerwatch.pages": trapper_item(hostid, "printerwatch.pages", "Страниц всего"),
        "printerwatch.supply_low": trapper_item(
            hostid, "printerwatch.supply_low", "Мало расходников"
        ),
        "printerwatch.last_poll": trapper_item(
            hostid, "printerwatch.last_poll", "Последний опрос (unixtime)"
        ),
    }
    if connection != "usb":
        items["printerwatch.uptime"] = trapper_item(
            hostid, "printerwatch.uptime", "Аптайм", units="uptime"
        )
        items["printerwatch.alerts"] = trapper_item(
            hostid, "printerwatch.alerts", "Активных событий принтера"
        )
    for color in colors:
        label = COLOR_LABELS.get(color, color)
        key = f"printerwatch.toner[{color}]"
        items[key] = trapper_item(
            hostid, key, f"Расходник: {label}", value_type=0, units="%"
        )
    return items


def summary_item_defs(hostid: str) -> dict[str, dict[str, Any]]:
    defs = {
        "printerwatch.printers_total": "Принтеров всего",
        "printerwatch.printers_online": "Принтеров онлайн (сеть)",
        "printerwatch.low_supplies": "Расходников на низком уровне",
        "printerwatch.events_open": "Открытых событий",
        "printerwatch.stock_low": "Картриджей пора заказывать",
    }
    return {
        key: trapper_item(hostid, key, name) for key, name in defs.items()
    }


def sync_items(
    token: str, hostid: str, desired: dict[str, dict[str, Any]]
) -> tuple[int, int, int]:
    """Привести items хоста к desired. Вернуть (создано, обновлено, удалено)."""
    existing_rows = call(
        "item.get",
        {
            "output": ["itemid", "key_", "name", "units", "value_type", "type"],
            "hostids": hostid,
        },
        token,
    )
    existing = {row["key_"]: row for row in existing_rows}
    to_create: list[dict[str, Any]] = []
    to_update: list[dict[str, Any]] = []
    for key, spec in desired.items():
        row = existing.get(key)
        if row is None:
            to_create.append(spec)
            continue
        upd: dict[str, Any] = {"itemid": row["itemid"]}
        changed = False
        if row["name"] != spec["name"]:
            upd["name"] = spec["name"]
            changed = True
        if row.get("units") != spec.get("units", ""):
            # единицы измерения не меняем у уже наполненных данных без нужды
            if row.get("value_type") in (0, 3):
                upd["units"] = spec.get("units", "")
                changed = True
        if changed:
            to_update.append(upd)
    obsolete = [
        row["itemid"]
        for key, row in existing.items()
        if key.startswith("printerwatch.") and key not in desired
    ]
    if obsolete:
        call("item.delete", obsolete, token)
    if to_update:
        call("item.update", to_update, token)
    if to_create:
        call("item.create", to_create, token)
    return len(to_create), len(to_update), len(obsolete)


def sync_triggers(
    token: str, hostid: str, desired: dict[str, dict[str, Any]]
) -> tuple[int, int, int]:
    """Привести триггеры хоста к desired (ключ = expression)."""
    rows = call(
        "trigger.get",
        {
            "output": ["triggerid", "description", "expression", "priority"],
            "hostids": hostid,
            "expandExpression": True,
        },
        token,
    )
    managed = [
        row
        for row in rows
        if "printerwatch." in (row.get("expression") or "")
    ]
    by_expression: dict[str, list[dict[str, Any]]] = {}
    for row in managed:
        by_expression.setdefault(row["expression"], []).append(row)
    obsolete: list[str] = []
    for expression, group in by_expression.items():
        if expression not in desired:
            obsolete.extend(row["triggerid"] for row in group)
        elif len(group) > 1:
            # Дубли с одинаковым выражением (например, от старой версии синка).
            obsolete.extend(row["triggerid"] for row in group[1:])
    existing = {
        expression: group[0] for expression, group in by_expression.items()
    }
    to_create: list[dict[str, Any]] = []
    to_update: list[dict[str, Any]] = []
    for expression, spec in desired.items():
        row = existing.get(expression)
        if row is None:
            to_create.append(
                {
                    "description": spec["description"],
                    "expression": expression,
                    "priority": spec["priority"],
                }
            )
            continue
        upd: dict[str, Any] = {"triggerid": row["triggerid"]}
        if row["description"] != spec["description"]:
            upd["description"] = spec["description"]
        if int(row["priority"]) != spec["priority"]:
            upd["priority"] = spec["priority"]
        if len(upd) > 1:
            to_update.append(upd)
    if obsolete:
        call("trigger.delete", obsolete, token)
    if to_update:
        call("trigger.update", to_update, token)
    if to_create:
        call("trigger.create", to_create, token)
    return len(to_create), len(to_update), len(obsolete)


def printer_trigger_defs(
    host: str, name: str, colors: list[str], *, is_usb: bool, has_snapshot: bool
) -> dict[str, dict[str, Any]]:
    defs: dict[str, dict[str, Any]] = {
        f"last(/{host}/printerwatch.online)=0": {
            "description": f"Принтер {name} ({host}) офлайн",
            "priority": 3,
        },
    }
    # Для USB без единого отчёта агента не шумим «нет данных».
    if not is_usb or has_snapshot:
        defs[f"nodata(/{host}/printerwatch.online,20m)=1"] = {
            "description": f"Нет данных от {name} 20 минут",
            "priority": 2,
        }
    for color in colors:
        label = COLOR_LABELS.get(color, color)
        defs[f"last(/{host}/printerwatch.toner[{color}])<15"] = {
            "description": f"Расходник ({label}) на {name} заканчивается",
            "priority": 2,
        }
        defs[f"last(/{host}/printerwatch.toner[{color}])<5"] = {
            "description": f"Расходник ({label}) на {name} критичен",
            "priority": 4,
        }
    return defs


SUMMARY_TRIGGERS = {
    f"last(/{zabbix.SUMMARY_HOST}/printerwatch.stock_low)>0": {
        "description": "Пора заказывать картриджи",
        "priority": 2,
    },
}


def main() -> None:
    if not ZABBIX_PASSWORD:
        sys.exit("Задайте ZABBIX_PASSWORD (env или /etc/printerwatch/zabbix.env)")
    settings = Settings.from_env()
    token = call("user.login", {"username": ZABBIX_USER, "password": ZABBIX_PASSWORD})
    groupid = ensure_group(token, "Printers")

    with db.session(settings) as conn:
        printers = list(db.list_printers(conn))
        latest = db.latest_snapshots(conn)
        colors_by_ip: dict[str, list[str]] = {}
        supplies_by_id: dict[int, list[Any]] = {}
        for printer in printers:
            pid = int(printer["id"])
            supplies = db.current_supplies(conn, pid)
            supplies_by_id[pid] = supplies
            colors_by_ip[str(printer["ip"])] = sorted(zabbix.toner_metrics(supplies))

    desired_hosts = [str(p["ip"]) for p in printers] + [zabbix.SUMMARY_HOST]
    found = call(
        "host.get",
        {
            "output": ["hostid", "host", "name"],
            "filter": {"host": desired_hosts},
        },
        token,
    )
    existing_hosts = {
        row["host"]: {"hostid": row["hostid"], "name": row["name"]} for row in found
    }

    totals = {"hosts_created": 0, "items": [0, 0, 0], "triggers": [0, 0, 0]}
    for printer in printers:
        ip = str(printer["ip"])
        is_usb = printer["connection"] == "usb"
        pid = int(printer["id"])
        colors = colors_by_ip.get(ip, [])
        hostid, created = ensure_host(
            token,
            groupid,
            existing_hosts,
            host=ip,
            name=str(printer["name"]),
            description=f"{printer['model'] or ''} · {printer['location'] or ''}".strip(" ·"),
            tags=[
                {"tag": "managed-by", "value": "printerwatch"},
                {"tag": "connection", "value": "usb" if is_usb else "network"},
            ],
        )
        totals["hosts_created"] += int(created)
        item_stats = sync_items(
            token, hostid, printer_item_defs(hostid, str(printer["connection"]), colors)
        )
        trigger_stats = sync_triggers(
            token,
            hostid,
            printer_trigger_defs(
                ip,
                str(printer["name"]),
                colors,
                is_usb=is_usb,
                has_snapshot=pid in latest,
            ),
        )
        for i in range(3):
            totals["items"][i] += item_stats[i]
            totals["triggers"][i] += trigger_stats[i]
        print(
            f"{ip}: {printer['name']} — items +{item_stats[0]} ~{item_stats[1]} -{item_stats[2]}, "
            f"триггеры +{trigger_stats[0]} ~{trigger_stats[1]} -{trigger_stats[2]}"
        )

    # Сводный хост printerwatch
    summary_id, created = ensure_host(
        token,
        groupid,
        existing_hosts,
        host=zabbix.SUMMARY_HOST,
        name="printerwatch",
        description="Сводные метрики printerwatch",
        tags=[
            {"tag": "managed-by", "value": "printerwatch"},
            {"tag": "connection", "value": "summary"},
        ],
    )
    totals["hosts_created"] += int(created)
    item_stats = sync_items(token, summary_id, summary_item_defs(summary_id))
    trigger_stats = sync_triggers(token, summary_id, SUMMARY_TRIGGERS)
    for i in range(3):
        totals["items"][i] += item_stats[i]
        totals["triggers"][i] += trigger_stats[i]
    print(
        f"{zabbix.SUMMARY_HOST}: сводка — items +{item_stats[0]} ~{item_stats[1]} -{item_stats[2]}, "
        f"триггеры +{trigger_stats[0]} ~{trigger_stats[1]} -{trigger_stats[2]}"
    )

    print(
        f"готово: хостов создано {totals['hosts_created']}, "
        f"items +{totals['items'][0]} ~{totals['items'][1]} -{totals['items'][2]}, "
        f"триггеры +{totals['triggers'][0]} ~{totals['triggers'][1]} -{totals['triggers'][2]}"
    )


if __name__ == "__main__":
    main()
