from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from printerwatch import db, ingest
from printerwatch.config import Settings
from printerwatch.ingest import IngestError


def make_settings(tmp: Path) -> Settings:
    return Settings(
        db_path=tmp / "test.db",
        printers_config=tmp / "printers.yaml",
        cartridges_config=tmp / "cartridges.yaml",
    )


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(self.tmp)
        db.init_db(self.settings)
        self.conn = db.connect(self.settings)
        self.pid = db.upsert_printer(
            self.conn, ip="USB-01", name="usb-test", connection="usb", monitor=False
        )
        with self.conn:
            self.conn.execute(
                "INSERT INTO installs(printer_id, model, color, installed_at, "
                "pages_at_install, notes) VALUES(?,?,?,?,?,?)",
                (
                    self.pid,
                    "HP CE285A",
                    "black",
                    "2026-12-01T00:00:00+00:00",
                    None,
                    "ревизия",
                ),
            )

    def tearDown(self) -> None:
        self.conn.close()

    def test_set_pages_creates_snapshot_and_baseline(self) -> None:
        printer = db.get_printer(self.conn, "USB-01")
        ingest.set_pages(self.conn, printer, 5500)
        snap = db.latest_snapshot(self.conn, self.pid)
        self.assertEqual(snap["page_count"], 5500)
        self.assertEqual(snap["status"], "USB (агент)")
        install = self.conn.execute(
            "SELECT pages_at_install FROM installs "
            "WHERE printer_id=? AND removed_at IS NULL",
            (self.pid,),
        ).fetchone()
        self.assertEqual(install["pages_at_install"], 5500)

    def test_set_pages_custom_status(self) -> None:
        printer = db.get_printer(self.conn, "USB-01")
        ingest.set_pages(self.conn, printer, 100, status="Ошибка подачи бумаги")
        snap = db.latest_snapshot(self.conn, self.pid)
        self.assertEqual(snap["status"], "Ошибка подачи бумаги")

    def test_set_pages_rejects_bad(self) -> None:
        printer = db.get_printer(self.conn, "USB-01")
        with self.assertRaises(IngestError):
            ingest.set_pages(self.conn, printer, -5)
        with self.assertRaises(IngestError):
            ingest.set_pages(self.conn, printer, True)

    def test_ingest_reports_batch(self) -> None:
        result = ingest.ingest_reports(
            self.settings,
            [
                {"printer": "USB-01", "pages": 6000, "status": "OK"},
                {"printer": "USB-99", "pages": 10},
                {"printer": "USB-01", "pages": -1},
                {"printer": "", "pages": 5},
            ],
        )
        self.assertEqual(result["applied"], ["usb-test"])
        reasons = {s["printer"]: s["reason"] for s in result["skipped"]}
        self.assertIn("не найден", reasons["USB-99"])
        self.assertIn("некорректный счётчик", reasons["USB-01"])
        self.assertIn("не указан принтер", reasons[""])
        snap = db.latest_snapshot(self.conn, self.pid)
        self.assertEqual(snap["page_count"], 6000)

    def test_baseline_set_only_once(self) -> None:
        printer = db.get_printer(self.conn, "USB-01")
        ingest.set_pages(self.conn, printer, 100)
        ingest.set_pages(self.conn, printer, 200)
        install = self.conn.execute(
            "SELECT pages_at_install FROM installs "
            "WHERE printer_id=? AND removed_at IS NULL",
            (self.pid,),
        ).fetchone()
        # база остаётся первой, копится только счётчик
        self.assertEqual(install["pages_at_install"], 100)


if __name__ == "__main__":
    unittest.main()
