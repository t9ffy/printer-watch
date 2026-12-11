from __future__ import annotations

import unittest

from printerwatch.snmp import (
    ALERT_CODES,
    build_alerts,
    build_supplies,
    decode_octets,
    detect_color,
    supply_state,
)


class FakeOctets:
    def __init__(self, value: bytes):
        self.value = value

    def asOctets(self) -> bytes:
        return self.value

    def __str__(self) -> str:
        return self.value.decode("utf-8", errors="replace")


class DecodeTests(unittest.TestCase):
    def test_hex_description(self) -> None:
        raw = "черный картридж HP CE505A".encode().hex()
        self.assertEqual(
            decode_octets(FakeOctets(f"0x{raw}".encode())),
            "черный картридж HP CE505A",
        )

    def test_plain(self) -> None:
        self.assertEqual(decode_octets(FakeOctets(b"TK-1150")), "TK-1150")

    def test_none(self) -> None:
        self.assertEqual(decode_octets(None), "")

    def test_no_such_object(self) -> None:
        self.assertEqual(
            decode_octets("No Such Object currently exists at this OID"), ""
        )


class ColorTests(unittest.TestCase):
    def test_kyocera_suffix(self) -> None:
        self.assertEqual(detect_color("TK-5230C"), "cyan")
        self.assertEqual(detect_color("TK-5230M"), "magenta")
        self.assertEqual(detect_color("TK-5230Y"), "yellow")
        self.assertEqual(detect_color("TK-5230K"), "black")

    def test_russian(self) -> None:
        self.assertEqual(detect_color("черный картридж"), "black")
        self.assertEqual(detect_color("Waste Toner Box"), "waste")


class SupplyTests(unittest.TestCase):
    def test_percent_and_state(self) -> None:
        supplies = build_supplies(
            descriptions={"1.1": FakeOctets(b"Black Cartridge TK-1200")},
            types={"1.1": "3"},
            maxes={"1.1": "3000"},
            levels={"1.1": "180"},
            low_warn=15,
            low_crit=5,
        )
        self.assertEqual(len(supplies), 1)
        supply = supplies[0]
        self.assertEqual(supply.color, "black")
        self.assertEqual(supply.percent, 6.0)
        self.assertEqual(supply.state, "low")

    def test_waste_is_not_low(self) -> None:
        self.assertEqual(supply_state(-3, None, "waste"), "ok")

    def test_unknown_level(self) -> None:
        self.assertEqual(supply_state(-2, None, "toner"), "unknown")


class AlertTests(unittest.TestCase):
    def test_numeric_description_ignored(self) -> None:
        alerts = build_alerts(
            severities={"1.1": "4"},
            groups={"1.1": "8"},
            codes={"1.1": "808"},
            descriptions={"1.1": "65867"},
            times={"1.1": "1"},
        )
        self.assertEqual(len(alerts), 1)
        self.assertIn("бумага", alerts[0].message.lower())
        self.assertEqual(alerts[0].severity, "warning")

    def test_power_up_ignored(self) -> None:
        self.assertNotIn(503, ALERT_CODES)

    def test_fuser_under_temperature_ignored(self) -> None:
        self.assertNotIn(1001, ALERT_CODES)


if __name__ == "__main__":
    unittest.main()
