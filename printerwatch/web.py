"""Встроенная веб-страница статуса (stdlib http.server)."""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import db, inventory, report
from .config import Settings

log = logging.getLogger(__name__)
WEBUI = Path(__file__).resolve().parent / "webui" / "index.html"


def payload(settings: Settings) -> dict[str, Any]:
    with db.session(settings) as conn:
        printers = db.list_printers(conn)
        latest = db.latest_snapshots(conn)
        result_printers: list[dict[str, Any]] = []
        for printer in printers:
            pid = int(printer["id"])
            snap = latest.get(pid)
            supplies = [dict(row) for row in db.current_supplies(conn, pid)]
            toner = [
                s["percent"]
                for s in supplies
                if s["kind"] in ("toner", "ink") and s["percent"] is not None
            ]
            installs = inventory.printer_installs(conn, pid, open_only=True)
            estimates = [
                item["percent_remaining"]
                for item in installs
                if item.get("percent_remaining") is not None
            ]
            usb = printer["connection"] == "usb"
            if snap:
                status = snap["status"]
            elif usb:
                status = "USB (вручную)"
            else:
                status = "нет данных"
            result_printers.append(
                {
                    "id": pid,
                    "ip": printer["ip"],
                    "name": printer["name"],
                    "location": printer["location"],
                    "model": printer["model"] or (snap["sys_descr"] if snap else ""),
                    "serial": printer["serial"],
                    "muted_until": printer["muted_until"],
                    "connection": printer["connection"],
                    "monitor": bool(printer["monitor"]),
                    "notes": printer["notes"],
                    "status": status,
                    "online": bool(snap["online"]) if snap else False,
                    "snmp_ok": bool(snap["snmp_ok"]) if snap else False,
                    "page_count": snap["page_count"] if snap else None,
                    "last_seen": snap["ts"] if snap else None,
                    "min_toner": min(toner)
                    if toner
                    else (min(estimates) if estimates else None),
                    "min_toner_estimate": not toner and bool(estimates),
                    "supplies": supplies,
                    "installs": installs,
                }
            )
        events = [dict(row) for row in db.list_events(conn, limit=12, only_open=True)]
        if not events:
            events = [dict(row) for row in db.list_events(conn, limit=8)]
        stock = inventory.stock_report(conn)
    return {
        "generated_at": db.utc_now_iso(),
        "timezone": settings.tz_name,
        "summary": report.summary(settings),
        "printers": result_printers,
        "events": events,
        "stock": stock,
    }


class Handler(BaseHTTPRequestHandler):
    settings: Settings

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            try:
                body = WEBUI.read_bytes()
            except OSError:
                self._send(500, b"webui not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif path in ("/api/status", "/api/status/"):
            body = json.dumps(payload(self.settings), ensure_ascii=False).encode(
                "utf-8"
            )
            self._send(200, body, "application/json; charset=utf-8")
        elif path == "/healthz":
            self._send(200, b'{"ok":true}', "application/json")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - %s", self.address_string(), fmt % args)


def start(settings: Settings) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"settings": settings})
    server = ThreadingHTTPServer((settings.web_host, settings.web_port), handler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, name="printerwatch-web", daemon=True
    )
    thread.start()
    log.info("Веб-страница: http://%s:%s", settings.web_host, settings.web_port)
    return server
