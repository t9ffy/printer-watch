from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from printerwatch import db
from printerwatch.config import Settings
from printerwatch.poll import detect_replacements, register_replacement
from printerwatch.snmp import Snapshot, Supply


def make_settings(tmp: Path) -> Settings:
    return Settings(
        db_path=tmp / "test.db",
        printers_config=tmp / "printers.yaml",
        cartridges_config=tmp / "cartridges.yaml",
    )


def cyan(percent: float) -> Supply:
    return Supply(
        idx="1.1",
        description="TK-5230C",
        type_code=3,
        kind="toner",
        color="cyan",
        level=int(percent * 22),
        max_capacity=2200,
        percent=percent,
        state="ok",
    )


class DetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(self.tmp)

    def test_detects_jump(self) -> None:
        snap = Snapshot(ip="10.1.1.65", supplies=[cyan(98.0)], page_count=100)
        prev_map = {"1.1": {"percent": 3.0, "state": "critical"}}
        found = detect_replacements(snap, prev_map, self.settings)
        self.assertEqual(len(found), 1)
        supply, prev_pct = found[0]
        self.assertEqual(supply.description, "TK-5230C")
        self.assertEqual(prev_pct, 3.0)

    def test_small_drift_not_detected(self) -> None:
        snap = Snapshot(ip="10.1.1.65", supplies=[cyan(20.0)], page_count=100)
        prev_map = {"1.1": {"percent": 10.0, "state": "low"}}
        self.assertEqual(detect_replacements(snap, prev_map, self.settings), [])

    def test_missing_prev_not_detected(self) -> None:
        snap = Snapshot(ip="10.1.1.65", supplies=[cyan(98.0)], page_count=100)
        self.assertEqual(detect_replacements(snap, {}, self.settings), [])

    def test_waste_ignored(self) -> None:
        waste = Supply(
            idx="1.5",
            description="Waste Toner Box",
            type_code=4,
            kind="waste",
            color="waste",
            level=-3,
            max_capacity=None,
            percent=None,
            state="ok",
        )
        snap = Snapshot(ip="10.1.1.65", supplies=[waste], page_count=100)
        self.assertEqual(
            detect_replacements(snap, {"1.5": {"percent": 1.0}}, self.settings), []
        )


class RegisterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(self.tmp)
        db.init_db(self.settings)
        self.conn = db.connect(self.settings)
        self.pid = db.upsert_printer(self.conn, ip="10.1.1.65", name="color")
        # открытая установка — старый картридж
        with self.conn:
            self.conn.execute(
                "INSERT INTO installs(printer_id, model, color, installed_at, "
                "pages_at_install, notes) VALUES(?,?,?,?,?,?)",
                (
                    self.pid,
                    "TK-5230C",
                    "cyan",
                    "2026-12-01T00:00:00+00:00",
                    100,
                    "старый",
                ),
            )

    def tearDown(self) -> None:
        self.conn.close()

    def register(self, ts="2026-12-12T10:00:00+00:00", settings=None):
        return register_replacement(
            self.conn,
            settings or self.settings,
            self.pid,
            cyan(98.0),
            3.0,
            23731,
            "color",
            ts=ts,
        )

    def test_register_replacement(self) -> None:
        closed = self.register()
        self.assertTrue(closed)
        rows = self.conn.execute(
            "SELECT model, color, removed_at, pages_at_remove FROM installs "
            "WHERE printer_id=? AND removed_at IS NOT NULL",
            (self.pid,),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pages_at_remove"], 23731)
        new = self.conn.execute(
            "SELECT model, color, pages_at_install, notes FROM installs "
            "WHERE printer_id=? AND removed_at IS NULL",
            (self.pid,),
        ).fetchone()
        self.assertEqual(new["model"], "TK-5230C")
        self.assertEqual(new["pages_at_install"], 23731)
        self.assertIn("авто", new["notes"])
        events = db.list_events(self.conn, limit=5)
        self.assertTrue(any(e["type"] == "cartridge_replaced" for e in events))

    def test_auto_stock_decrements(self) -> None:
        from printerwatch import inventory

        inventory.ensure_cartridge(
            self.conn, "TK-5230C", color="cyan", yield_pages=2200
        )
        inventory.add_stock(self.conn, "TK-5230C", 2)
        self.register()
        row = self.conn.execute(
            "SELECT stock_qty FROM cartridges WHERE model='TK-5230C'"
        ).fetchone()
        self.assertEqual(row["stock_qty"], 1)
        moves = self.conn.execute(
            "SELECT qty, reason, note FROM stock_moves"
        ).fetchall()
        self.assertTrue(
            any(m["reason"] == "replace" and "авто" in m["note"] for m in moves)
        )
        event = db.list_events(self.conn, limit=1)[0]
        self.assertIn("остаток 1 шт.", event["message"])

    def test_auto_stock_empty_warehouse(self) -> None:
        from printerwatch import inventory

        inventory.ensure_cartridge(
            self.conn, "TK-5230C", color="cyan", yield_pages=2200
        )
        self.register()
        row = self.conn.execute(
            "SELECT stock_qty FROM cartridges WHERE model='TK-5230C'"
        ).fetchone()
        self.assertEqual(row["stock_qty"], 0)  # в минус не уходим
        event = db.list_events(self.conn, limit=1)[0]
        self.assertIn("не было остатка", event["message"])

    def test_auto_stock_disabled_gives_hint(self) -> None:
        from printerwatch import inventory

        settings = make_settings(self.tmp)
        settings.auto_stock = False
        inventory.ensure_cartridge(
            self.conn, "TK-5230C", color="cyan", yield_pages=2200
        )
        inventory.add_stock(self.conn, "TK-5230C", 2)
        self.register(settings=settings)
        row = self.conn.execute(
            "SELECT stock_qty FROM cartridges WHERE model='TK-5230C'"
        ).fetchone()
        self.assertEqual(row["stock_qty"], 2)  # склад не тронут
        event = db.list_events(self.conn, limit=1)[0]
        self.assertIn("/stock remove TK-5230C 1", event["message"])


if __name__ == "__main__":
    unittest.main()
