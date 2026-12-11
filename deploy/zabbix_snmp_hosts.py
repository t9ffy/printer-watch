#!/usr/bin/env python3
"""Добавить в Zabbix SNMP-хосты (коммутаторы, роутеры).

Использование:
    ZABBIX_PASSWORD=... python3 deploy/zabbix_snmp_hosts.py \\
        --template "Generic by SNMP" --extra-template "Interfaces by SNMP" \\
        --group "Network" 10.1.1.30 10.1.1.31 ...

Создаёт хосты с SNMP-интерфейсом v2c (community из макроса {$SNMP_COMMUNITY},
по умолчанию public) и привязывает шаблоны. Существующие хосты пропускает.

Переменные окружения: ZABBIX_URL, ZABBIX_USER, ZABBIX_PASSWORD.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

ZABBIX_URL = os.environ.get("ZABBIX_URL", "http://127.0.0.1:8081/api_jsonrpc.php")
ZABBIX_USER = os.environ.get("ZABBIX_USER", "Admin")
ZABBIX_PASSWORD = os.environ.get("ZABBIX_PASSWORD", "")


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


def find_template(token: str, name: str) -> str:
    for field in ("host", "name"):
        found = call(
            "template.get", {"output": ["templateid"], "filter": {field: [name]}}, token
        )
        if found:
            return found[0]["templateid"]
    sys.exit(f"Шаблон «{name}» не найден в Zabbix")


def ensure_group(token: str, name: str) -> str:
    groups = call(
        "hostgroup.get", {"output": ["groupid"], "filter": {"name": [name]}}, token
    )
    if groups:
        return groups[0]["groupid"]
    return call("hostgroup.create", {"name": name}, token)["groupids"][0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", required=True, help="основной шаблон")
    parser.add_argument(
        "--extra-template", action="append", default=[], help="дополнительные шаблоны"
    )
    parser.add_argument("--group", default="Network", help="группа хостов")
    parser.add_argument("--community", default="public", help="SNMP community")
    parser.add_argument("ips", nargs="+", help="IP-адреса устройств")
    args = parser.parse_args()

    if not ZABBIX_PASSWORD:
        sys.exit("Задайте ZABBIX_PASSWORD")

    token = call("user.login", {"username": ZABBIX_USER, "password": ZABBIX_PASSWORD})
    groupid = ensure_group(token, args.group)
    templateids = [
        {"templateid": find_template(token, args.template)},
        *({"templateid": find_template(token, extra)} for extra in args.extra_template),
    ]

    existing = {h["host"] for h in call("host.get", {"output": ["host"]}, token)}
    for ip in args.ips:
        if ip in existing:
            print(f"{ip}: уже есть, пропускаю")
            continue
        call(
            "host.create",
            {
                "host": ip,
                "name": ip,
                "groups": [{"groupid": groupid}],
                "templates": templateids,
                "interfaces": [
                    {
                        "type": 2,
                        "main": 1,
                        "useip": 1,
                        "ip": ip,
                        "dns": "",
                        "port": "161",
                        "details": {
                            "version": 2,
                            "community": "{$SNMP_COMMUNITY}",
                            "bulk": 1,
                        },
                    }
                ],
                "macros": [{"macro": "{$SNMP_COMMUNITY}", "value": args.community}],
            },
            token,
        )
        print(
            f"{ip}: создан (шаблоны: {', '.join([args.template, *args.extra_template])})"
        )
    print("готово")


if __name__ == "__main__":
    main()
