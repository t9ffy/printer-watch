from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from printerwatch import db
from printerwatch.config import Settings
from printerwatch.zabbix import (
    STATUS_ERROR,
    STATUS_OFFLINE,
    STATUS_OK,
    STATUS_PRINTING,
    STATUS_WARNING,
    ZabbixSendError,
    build_items,
    build_request,
    normalize_toner_color,
    parse_response,
    parse_target,
    snapshot_status_code,
    toner_metrics,
)


class ProtocolTests(unittest.TestCase):
    def test_parse_target_default_port(self) -> None:
        self.assertEqual(parse_target("127.0.0.1"), ("127.0.0.1", 10051))
        self.assertEqual(parse_target("zbx.local:10052"), ("zbx.local", 10052))

    def test_parse_target_empty(self) -> None:
        with self.assertRaises(ZabbixSendError):
            parse_target("")

    def test_build_request_frame(self) -> None:
        items = [{"host": "h", "key": "k", "value": "1"}]
        frame = build_request(items)
        self.assertEqual(frame[:5], b"ZBXD\x01")
        length = int.from_bytes(frame[5:13], "little")
        payload = json.loads(frame[13:])
        self.assertEqual(length, len(frame) - 13)
        self.assertEqual(payload["request"], "sender data")
        self.assertEqual(payload["data"], items)

    def test_parse_response_roundtrip(self) -> None:
        body = json.dumps({"response": "success", "info": "processed: 3"}).encode(
            "utf-8"
        )
        frame = b"ZBXD\x01" + len(body).to_bytes(8, "little") + body
        result = parse_response(frame)
        self.assertEqual(result["response"], "success")
        self.assertIn("processed", result["info"])

    def test_parse_response_bad(self) -> None:
        with self.assertRaises(ZabbixSendError):
            parse_response(b"garbage")


class HelperTests(unittest.TestCase):
    def test_normalize_color(self) -> None:
        self.assertEqual(normalize_toner_color("", True), "black")
        self.assertEqual(normalize_toner_color("", False), "unknown")
        self.assertEqual(normalize_toner_color("Cyan", False), "cyan")

    def test_toner_metrics_unknown_mono(self) -> None:
        rows = [
            {"kind": "toner", "color": "", "percent": 21.0},
            {"kind": "waste", "color": "waste", "percent": None},
        ]
        self.assertEqual(toner_metrics(rows), {"black": 21.0})

    def test_toner_metrics_color(self) -> None:
        rows = [
            {"kind": "toner", "color": "cyan", "percent": 50.0},
            {"kind": "toner", "color": "magenta", "percent": 40.0},
        ]
        self.assertEqual(toner_metrics(rows), {"cyan": 50.0, "magenta": 40.0})

    def test_status_network(self) -> None:
        self.assertEqual(
            snapshot_status_code(
                is_usb=False, online=False, snmp_ok=False, status="", alerts=[]
            ),
            STATUS_OFFLINE,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=False, online=True, snmp_ok=False, status="", alerts=[]
            ),
            STATUS_WARNING,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=False,
                online=True,
                snmp_ok=True,
                status="Ожидание",
                alerts=[],
            ),
            STATUS_OK,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=False,
                online=True,
                snmp_ok=True,
                status="Печать",
                alerts=[],
            ),
            STATUS_PRINTING,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=False,
                online=True,
                snmp_ok=True,
                status="Ожидание",
                alerts=[{"severity": "warning"}],
            ),
            STATUS_WARNING,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=False,
                online=True,
                snmp_ok=True,
                status="Ожидание",
                alerts=[{"severity": "critical"}],
            ),
            STATUS_ERROR,
        )

    def test_status_usb(self) -> None:
        self.assertEqual(
            snapshot_status_code(
                is_usb=True, online=True, snmp_ok=False, status="Нет бумаги", alerts=[]
            ),
            STATUS_ERROR,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=True, online=True, snmp_ok=False, status="Мало тонера", alerts=[]
            ),
            STATUS_WARNING,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=True, online=True, snmp_ok=False, status="Печать", alerts=[]
            ),
            STATUS_PRINTING,
        )
        self.assertEqual(
            snapshot_status_code(
                is_usb=True, online=True, snmp_ok=False, status="Готов", alerts=[]
            ),
            STATUS_OK,
        )


def make_settings(tmp: str) -> Settings:
    return Settings(
        db_path=Path(tmp) / "test.db",
        printers_config=Path(tmp) / "printers.yaml",
        cartridges_config=Path(tmp) / "cartridges.yaml",
        low_warn=15.0,
        low_crit=5.0,
    )


class BuildItemsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = make_settings(self._tmp.name)
        db.init_db(self.settings)
        with db.session(self.settings) as conn:
            net_id = db.upsert_printer(
                conn,
                ip="10.1.1.71",
                name="kyocera-m2135dn-71",
                connection="network",
            )
            db.insert_snapshot(
                conn,
                printer_id=net_id,
                online=True,
                snmp_ok=True,
                status="Ожидание",
                status_code=3,
                page_count=1000,
                sys_descr="",
                sys_uptime=123456,  # сотые доли секунды
                supplies_json="[]",
                alerts_json=json.dumps([]),
                ts="2026-12-24T10:00:00+00:00",
            )
            db.replace_current_supplies(
                conn,
                net_id,
                [
                    {
                        "idx": "1.1",
                        "description": "TK-1150",
                        "kind": "toner",
                        "color": "",
                        "level": 300,
                        "max_capacity": 3000,
                        "percent": 10.0,
                        "state": "low",
                    }
                ],
            )
            usb_id = db.upsert_printer(
                conn,
                ip="USB-03",
                name="usb-m404dn-fo1",
                connection="usb",
                monitor=False,
            )
            db.insert_snapshot(
                conn,
                printer_id=usb_id,
                online=True,
                snmp_ok=False,
                status="Нет бумаги",
                status_code=None,
                page_count=500,
                sys_descr="",
                sys_uptime=None,
                supplies_json="[]",
                alerts_json="[]",
                ts="2026-12-24T10:05:00+00:00",
            )
            conn.execute(
                "INSERT INTO cartridges(model, kind, color, yield_pages, stock_qty, "
                "min_stock, created_at, updated_at) VALUES('TK-1150','toner','black',3000,0,1,"
                "'2026-12-24T00:00:00+00:00','2026-12-24T00:00:00+00:00')"
            )
            conn.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _by_host_key(self) -> dict[tuple[str, str], str]:
        with db.session(self.settings) as conn:
            items = build_items(conn, self.settings)
        return {(i["host"], i["key"]): i["value"] for i in items}

    def test_network_items(self) -> None:
        items = self._by_host_key()
        self.assertEqual(items[("10.1.1.71", "printerwatch.online")], "1")
        self.assertEqual(items[("10.1.1.71", "printerwatch.pages")], "1000")
        self.assertEqual(items[("10.1.1.71", "printerwatch.uptime")], "1234")
        self.assertEqual(items[("10.1.1.71", "printerwatch.alerts")], "0")
        self.assertEqual(items[("10.1.1.71", "printerwatch.status")], str(STATUS_OK))
        # пустой цвет у единственного тонера нормализуется в black
        self.assertEqual(items[("10.1.1.71", "printerwatch.toner[black]")], "10.0")
        self.assertNotIn(("10.1.1.71", "printerwatch.toner[unknown]"), items)
        self.assertEqual(items[("10.1.1.71", "printerwatch.supply_low")], "1")
        self.assertIn(("10.1.1.71", "printerwatch.last_poll"), items)

    def test_usb_items(self) -> None:
        items = self._by_host_key()
        self.assertEqual(items[("USB-03", "printerwatch.online")], "1")
        self.assertEqual(items[("USB-03", "printerwatch.pages")], "500")
        self.assertEqual(items[("USB-03", "printerwatch.status")], str(STATUS_ERROR))
        self.assertIn(("USB-03", "printerwatch.last_poll"), items)
        # сетевые поля у USB не отправляются
        self.assertNotIn(("USB-03", "printerwatch.uptime"), items)
        self.assertNotIn(("USB-03", "printerwatch.alerts"), items)
        self.assertNotIn(("USB-03", "printerwatch.supply_low"), items)

    def test_summary_items(self) -> None:
        items = self._by_host_key()
        self.assertEqual(items[("printerwatch", "printerwatch.printers_total")], "2")
        self.assertEqual(items[("printerwatch", "printerwatch.printers_online")], "1")
        self.assertEqual(items[("printerwatch", "printerwatch.low_supplies")], "1")
        self.assertEqual(items[("printerwatch", "printerwatch.events_open")], "0")
        self.assertEqual(items[("printerwatch", "printerwatch.stock_low")], "1")


if __name__ == "__main__":
    unittest.main()
