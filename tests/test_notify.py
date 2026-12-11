from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from printerwatch import db, notify
from printerwatch.config import Settings


def make_settings(tmp: Path) -> Settings:
    return Settings(
        db_path=tmp / "test.db",
        printers_config=tmp / "printers.yaml",
        cartridges_config=tmp / "cartridges.yaml",
    )


class NotifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(self.tmp)
        db.init_db(self.settings)
        with db.session(self.settings) as conn:
            pid = db.upsert_printer(conn, ip="10.1.1.1", name="test <printer>")
            db.insert_snapshot(
                conn,
                printer_id=pid,
                online=True,
                snmp_ok=True,
                status="Ожидание",
                status_code=3,
                page_count=100,
                sys_descr="",
                sys_uptime=None,
                supplies_json="[]",
                alerts_json="[]",
            )
            db.replace_current_supplies(
                conn,
                pid,
                [
                    {
                        "idx": "1.1",
                        "description": "TK-1150",
                        "kind": "toner",
                        "color": "black",
                        "level": 300,
                        "max_capacity": 3000,
                        "percent": 10.0,
                        "state": "low",
                    }
                ],
            )

    def test_format_event_escapes_html(self) -> None:
        event = {
            "severity": "critical",
            "ts": db.utc_now_iso(),
            "message": "<script>alert(1)</script>",
            "printer_ip": "10.1.1.1",
        }
        text = notify.format_event(event, self.settings)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)

    def test_digest_contains_summary(self) -> None:
        text = notify.digest_text(self.settings)
        self.assertIn("Онлайн", text)
        self.assertIn("test &lt;printer&gt;", text)
        self.assertIn("Тонер", text)


if __name__ == "__main__":
    unittest.main()
