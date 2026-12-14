#!/usr/bin/env python3
"""Разовая дофиксация замен по истории снапшотов.

Ищет скачки уровня расходников вверх (>= PRINTERWATCH_REPLACE_JUMP) в уже
собранной истории и регистрирует замены/заправки с базовым счётчиком на
момент скачка. Повторный запуск безопасен: уже зафиксированные скачки
пропускаются по времени установки.

Запуск на VM:
    sudo -u printerwatch env PRINTERWATCH_DB=... \
        /opt/printerwatch/.venv/bin/python /opt/printerwatch/deploy/backfill_replacements.py
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printerwatch import db
from printerwatch.config import Settings
from printerwatch.poll import register_replacement
from printerwatch.snmp import Supply

WATCHED_KINDS = ("toner", "ink", "drum", "developer")


def main() -> None:
    settings = Settings.from_env()
    jump = settings.replace_jump
    with db.session(settings) as conn:
        printers = [p for p in db.list_printers(conn) if p["connection"] != "usb"]
        for printer in printers:
            pid = int(printer["id"])
            rows = conn.execute(
                "SELECT ts, page_count, supplies_json FROM snapshots "
                "WHERE printer_id=? AND supplies_json != '[]' ORDER BY ts, id",
                (pid,),
            ).fetchall()
            last_pct: dict[str, float] = {}
            for row in rows:
                try:
                    supplies = json.loads(row["supplies_json"])
                except json.JSONDecodeError:
                    continue
                for s in supplies:
                    if s.get("kind") not in WATCHED_KINDS or s.get("percent") is None:
                        continue
                    idx = str(s.get("idx"))
                    pct = float(s["percent"])
                    prev = last_pct.get(idx)
                    if prev is not None and pct - prev >= jump:
                        color = s.get("color") or "black"
                        exists = conn.execute(
                            "SELECT 1 FROM installs WHERE printer_id=? AND color=? "
                            "AND installed_at=? LIMIT 1",
                            (pid, color, row["ts"]),
                        ).fetchone()
                        if not exists:
                            supply = Supply(
                                idx=idx,
                                description=s.get("description") or "",
                                type_code=s.get("type_code"),
                                kind=s.get("kind") or "",
                                color=color,
                                level=s.get("level"),
                                max_capacity=s.get("max_capacity"),
                                percent=pct,
                                state=s.get("state") or "",
                            )
                            register_replacement(
                                conn,
                                settings,
                                pid,
                                supply,
                                prev,
                                row["page_count"],
                                printer["name"],
                                ts=row["ts"],
                            )
                            print(
                                f"{printer['ip']}: {supply.description or color} "
                                f"{prev:.0f}% -> {pct:.0f}% в {row['ts']}, "
                                f"база {row['page_count']} стр."
                            )
                    # обновляем всегда, даже если скачок уже был записан
                    last_pct[idx] = pct
    print("готово")


if __name__ == "__main__":
    main()
