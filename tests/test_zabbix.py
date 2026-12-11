from __future__ import annotations

import json
import unittest
from pathlib import Path

from printerwatch.config import Settings
from printerwatch.snmp import Snapshot, Supply
from printerwatch.zabbix import (
    ZabbixSendError,
    build_request,
    items_from_snapshots,
    parse_response,
    parse_target,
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


def make_settings() -> Settings:
    return Settings(
        db_path=Path("test.db"),
        printers_config=Path("printers.yaml"),
        cartridges_config=Path("cartridges.yaml"),
    )


class ItemsTests(unittest.TestCase):
    def test_items_from_snapshots(self) -> None:
        settings = make_settings()
        snap = Snapshot(
            ip="10.1.1.63",
            online=True,
            snmp_ok=True,
            page_count=1000,
            supplies=[
                Supply(
                    idx="1.1",
                    description="TK-1150",
                    type_code=3,
                    kind="toner",
                    color="black",
                    level=300,
                    max_capacity=3000,
                    percent=10.0,
                    state="low",
                ),
                Supply(
                    idx="1.2",
                    description="Waste",
                    type_code=4,
                    kind="waste",
                    color="waste",
                    level=-3,
                    max_capacity=None,
                    percent=None,
                    state="ok",
                ),
            ],
        )
        items = items_from_snapshots([snap], settings)
        by_key = {item["key"]: item["value"] for item in items}
        self.assertEqual(by_key["printerwatch.online"], "1")
        self.assertEqual(by_key["printerwatch.pages"], "1000")
        self.assertEqual(by_key["printerwatch.toner[black]"], "10.0")
        # тонер ниже порога 15
        self.assertEqual(by_key["printerwatch.supply_low"], "1")
        # waste не должен попасть в метрики
        self.assertNotIn("printerwatch.toner[waste]", by_key)

    def test_offline_printer(self) -> None:
        settings = make_settings()
        snap = Snapshot(ip="10.1.1.250", online=False, snmp_ok=False)
        items = items_from_snapshots([snap], settings)
        by_key = {item["key"]: item["value"] for item in items}
        self.assertEqual(by_key["printerwatch.online"], "0")
        self.assertNotIn("printerwatch.pages", by_key)


if __name__ == "__main__":
    unittest.main()
