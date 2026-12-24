"""Встроенная веб-страница статуса (stdlib http.server)."""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import db, ingest, inventory, report
from . import zabbix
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
        merged: dict[int, dict] = {}
        for row in db.list_events(conn, limit=150):
            ev = dict(row)
            merged[ev["id"]] = ev
        for row in db.list_events(conn, limit=100, only_open=True):
            ev = dict(row)
            merged.setdefault(ev["id"], ev)
        events = sorted(merged.values(), key=lambda e: (e["ts"] or ""), reverse=True)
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

    def _can_edit(self) -> bool:
        """Правки: токен из env (если задан) + запрос из приватной сети."""
        token = self.settings.web_edit_token
        if token:
            supplied = self.headers.get("X-Edit-Token", "")
            if not hmac.compare_digest(supplied, token):
                return False
        try:
            address = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return address.is_private or address.is_loopback

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/stock":
            self._post_stock()
            return
        if path == "/api/ingest":
            self._post_ingest()
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def _post_ingest(self) -> None:
        """Отчёты агентов USB-принтеров (issue #3)."""
        if not self._can_edit():
            self._send_json(403, {"error": "forbidden"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 256_000:
            self._send_json(400, {"error": "bad content length"})
            return
        try:
            data = json.loads(self.rfile.read(length))
            reports = data.get("reports")
            if not isinstance(reports, list) or not reports or len(reports) > 200:
                raise ValueError("reports должен быть непустым списком")
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        result = ingest.ingest_reports(self.settings, reports)
        zabbix.push_status_blocking(self.settings)
        self._send_json(200, result)

    def _post_stock(self) -> None:
        if not self._can_edit():
            self._send_json(403, {"error": "forbidden"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 64_000:
            self._send_json(400, {"error": "bad content length"})
            return
        try:
            data = json.loads(self.rfile.read(length))
            items = data.get("items")
            if not isinstance(items, dict) or not items or len(items) > 200:
                raise ValueError("items должен быть непустым объектом")
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        try:
            with db.session(self.settings) as conn:
                inventory.set_stock_many(conn, items, note="веб-страница")
            zabbix.push_status_blocking(self.settings)
        except inventory.InventoryError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, {"ok": True})

    def _send_json(self, code: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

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
