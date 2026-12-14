from __future__ import annotations

import tempfile
import unittest
from datetime import UTC
from pathlib import Path

from printerwatch import db, inventory
from printerwatch.config import Settings


def make_settings(tmp: Path) -> Settings:
    return Settings(
        db_path=tmp / "test.db",
        printers_config=tmp / "printers.yaml",
        cartridges_config=tmp / "cartridges.yaml",
    )


class InventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(self.tmp)
        db.init_db(self.settings)
        self.conn = db.connect(self.settings)
        self.printer_id = db.upsert_printer(
            self.conn, ip="10.1.1.67", name="test-printer", model="M2735dn"
        )
        self.printer = db.get_printer(self.conn, "10.1.1.67")
        inventory.ensure_cartridge(
            self.conn, "TK-1200", color="black", yield_pages=3000
        )

    def tearDown(self) -> None:
        self.conn.close()

    def snapshot(self, pages: int) -> None:
        db.insert_snapshot(
            self.conn,
            printer_id=self.printer_id,
            online=True,
            snmp_ok=True,
            status="Ожидание",
            status_code=3,
            page_count=pages,
            sys_descr="",
            sys_uptime=None,
            supplies_json="[]",
            alerts_json="[]",
        )

    def test_install_replace_and_stock(self) -> None:
        inventory.add_stock(self.conn, "TK-1200", 2)
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1200")["stock_qty"], 2)
        self.snapshot(1000)
        row = inventory.install(self.conn, self.printer, "TK-1200")
        self.assertEqual(row["pages_at_install"], 1000)
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1200")["stock_qty"], 1)

        with self.assertRaises(inventory.InventoryError):
            inventory.install(self.conn, self.printer, "TK-1200")

        self.snapshot(1500)
        installs = inventory.printer_installs(self.conn, self.printer_id)
        self.assertEqual(installs[0]["pages_used"], 500)
        self.assertEqual(installs[0]["pages_remaining"], 2500)
        self.assertEqual(installs[0]["percent_remaining"], 83.3)

        old, new = inventory.replace(self.conn, self.printer, "TK-1200")
        self.assertEqual(old["pages_at_remove"], 1500)
        self.assertEqual(new["pages_at_install"], 1500)
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1200")["stock_qty"], 0)

    def test_install_without_stock_allowed(self) -> None:
        self.snapshot(10)
        row = inventory.install(self.conn, self.printer, "TK-1200", consume_stock=False)
        self.assertEqual(row["model"], "TK-1200")
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1200")["stock_qty"], 0)

    def test_cannot_replace_without_install(self) -> None:
        with self.assertRaises(inventory.InventoryError):
            inventory.replace(self.conn, self.printer, "TK-1200")

    def test_set_stock_many_atomic(self) -> None:
        inventory.ensure_cartridge(
            self.conn, "TK-1150", color="black", yield_pages=3000
        )
        updated = inventory.set_stock_many(
            self.conn, {"TK-1200": 4, "TK-1150": 2}, note="test"
        )
        self.assertEqual(len(updated), 2)
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1200")["stock_qty"], 4)
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1150")["stock_qty"], 2)
        moves = self.conn.execute("SELECT COUNT(*) c FROM stock_moves").fetchone()["c"]
        self.assertEqual(moves, 2)

        # Неизвестная модель откатывает всю пачку
        with self.assertRaises(inventory.InventoryError):
            inventory.set_stock_many(self.conn, {"TK-1200": 1, "NOPE": 1})
        self.assertEqual(inventory.find_cartridge(self.conn, "TK-1200")["stock_qty"], 4)

    def test_color_cartridge_groups(self) -> None:
        self.assertTrue(inventory.is_color_cartridge("C822 Black"))
        self.assertTrue(inventory.is_color_cartridge("tk-5230k"))
        self.assertFalse(inventory.is_color_cartridge("TK-1150"))
        self.assertFalse(inventory.is_color_cartridge("HP CF259A"))
        report = inventory.stock_report(self.conn)
        groups = {row["model"]: row["group"] for row in report}
        self.assertEqual(groups["TK-1200"], "mono")
        report_models = {row["model"] for row in report}
        self.assertNotIn("TK-5220C", report_models)


class EventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = make_settings(self.tmp)
        db.init_db(self.settings)
        self.conn = db.connect(self.settings)

    def tearDown(self) -> None:
        self.conn.close()

    def test_dedup_and_resolve(self) -> None:
        first = db.add_event(
            self.conn,
            printer_id=None,
            type_="offline",
            severity="critical",
            message="down",
            dedup_key="offline:1",
        )
        self.assertIsNotNone(first)
        second = db.add_event(
            self.conn,
            printer_id=None,
            type_="offline",
            severity="critical",
            message="down",
            dedup_key="offline:1",
        )
        self.assertIsNone(second)
        self.assertEqual(db.count_open_events(self.conn), 1)
        db.resolve_event(self.conn, "offline:1")
        self.assertEqual(db.count_open_events(self.conn), 0)
        third = db.add_event(
            self.conn,
            printer_id=None,
            type_="offline",
            severity="critical",
            message="down",
            dedup_key="offline:1",
        )
        self.assertIsNotNone(third)


class PageReportTests(unittest.TestCase):
    def test_page_deltas(self) -> None:
        from datetime import datetime, timedelta

        from printerwatch import report

        tmp = Path(tempfile.mkdtemp())
        settings = make_settings(tmp)
        db.init_db(settings)
        conn = db.connect(settings)
        pid = db.upsert_printer(conn, ip="10.1.1.1", name="p")
        for pages in (100, 150, 200):
            db.insert_snapshot(
                conn,
                printer_id=pid,
                online=True,
                snmp_ok=True,
                status="ok",
                status_code=3,
                page_count=pages,
                sys_descr="",
                sys_uptime=None,
                supplies_json="[]",
                alerts_json="[]",
            )
        stats = report.page_deltas(conn, datetime.now(UTC) - timedelta(hours=1))
        self.assertEqual(stats[pid]["pages"], 100)
        conn.close()


if __name__ == "__main__":
    unittest.main()
