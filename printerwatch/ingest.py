"""Приём счётчиков/статусов USB-принтеров от агентов (issue #3)."""

from __future__ import annotations

from typing import Any

from . import db
from .config import Settings


class IngestError(RuntimeError):
    pass


def set_pages(
    conn: Any,
    printer: Any,
    pages: int,
    status: str | None = None,
    ts: str | None = None,
) -> None:
    """Записать счётчик страниц для принтера (вручную или от агента).

    Создаёт снимок и проставляет базовый счётчик открытым установкам
    картриджей, у которых он ещё не задан.
    """
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 0:
        raise IngestError(f"Некорректный счётчик страниц: {pages}")
    if not status:
        status = (
            "USB (агент)"
            if printer["connection"] == "usb"
            else "Счётчик обновлён вручную"
        )
    db.insert_snapshot(
        conn,
        printer_id=int(printer["id"]),
        online=1,
        snmp_ok=0,
        status=status,
        status_code=None,
        page_count=pages,
        sys_descr="",
        sys_uptime=None,
        supplies_json="[]",
        alerts_json="[]",
        ts=ts,
    )
    with conn:
        conn.execute(
            "UPDATE installs SET pages_at_install=? "
            "WHERE printer_id=? AND removed_at IS NULL AND pages_at_install IS NULL",
            (pages, int(printer["id"])),
        )


def ingest_reports(settings: Settings, reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Применить пачку отчётов агента: [{printer, pages, status?, ts?}]."""
    applied: list[str] = []
    skipped: list[dict[str, str]] = []
    with db.session(settings) as conn:
        for report in reports:
            ref = str(report.get("printer") or "").strip()
            if not ref:
                skipped.append({"printer": "", "reason": "не указан принтер"})
                continue
            pages = report.get("pages")
            if not isinstance(pages, int) or isinstance(pages, bool) or pages < 0:
                skipped.append(
                    {"printer": ref, "reason": f"некорректный счётчик: {pages}"}
                )
                continue
            printer = db.get_printer(conn, ref)
            if not printer:
                skipped.append({"printer": ref, "reason": "принтер не найден"})
                continue
            set_pages(
                conn,
                printer,
                pages,
                status=report.get("status") or None,
                ts=report.get("ts") or None,
            )
            applied.append(printer["name"])
    return {"ok": True, "applied": applied, "skipped": skipped}
