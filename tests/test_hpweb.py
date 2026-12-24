from __future__ import annotations

import unittest

from printerwatch.hpweb import (
    HpLevel,
    apply_levels,
    looks_like_hp,
    parse_consumable_xml,
    parse_legacy_html,
)
from printerwatch.snmp import SnmpAuth, SnmpError, Supply

LEDM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ccdyn:ConsumableConfigDyn xmlns:ccdyn="http://www.hp.com/schemas/imaging/con/ledm/consumableconfigdyn/2007/11/19"
    xmlns:dd="http://www.hp.com/schemas/imaging/con/dictionaries/1.0/">
  <ccdyn:ConsumableInfo>
    <dd:ConsumableLabelCode>K</dd:ConsumableLabelCode>
    <dd:ConsumableTypeEnum>toner</dd:ConsumableTypeEnum>
    <dd:ConsumableLifeState>
      <dd:ConsumableState>ok</dd:ConsumableState>
      <dd:IsRefilled>false</dd:IsRefilled>
    </dd:ConsumableLifeState>
    <dd:ConsumablePercentageLevelRemaining>37</dd:ConsumablePercentageLevelRemaining>
    <dd:ProductNumber>CF259A</dd:ProductNumber>
  </ccdyn:ConsumableInfo>
</ccdyn:ConsumableConfigDyn>
"""

REFILLED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ccdyn:ConsumableConfigDyn xmlns:ccdyn="http://www.hp.com/schemas/imaging/con/ledm/consumableconfigdyn/2007/11/19"
    xmlns:dd="http://www.hp.com/schemas/imaging/con/dictionaries/1.0/">
  <ccdyn:ConsumableInfo>
    <dd:ConsumableLabelCode>K</dd:ConsumableLabelCode>
    <dd:ConsumableLifeState><dd:IsRefilled>true</dd:IsRefilled></dd:ConsumableLifeState>
  </ccdyn:ConsumableInfo>
</ccdyn:ConsumableConfigDyn>
"""

LEGACY_HTML = """
<table><tr>
  <td class="supplyTonerGif"><img src="/hp/device/Images/Black_Toner.gif" alt=""></td>
  <td class="supplyName width80">Черный картридж стороннего поставщика*<br />
    Закажите деталь HP: CE505A</td>
  <td class="supplyName width10">21%</td>
</tr></table>
"""


class ParserTests(unittest.TestCase):
    def test_ledm_percentage(self) -> None:
        levels = parse_consumable_xml(LEDM_XML)
        self.assertEqual(len(levels), 1)
        self.assertEqual(levels[0].color, "black")
        self.assertEqual(levels[0].percent, 37.0)
        self.assertEqual(levels[0].label, "CF259A")
        self.assertFalse(levels[0].refilled)

    def test_ledm_refilled_without_percentage(self) -> None:
        self.assertEqual(parse_consumable_xml(REFILLED_XML), [])

    def test_ledm_broken_xml(self) -> None:
        self.assertEqual(parse_consumable_xml("<not-xml"), [])

    def test_legacy_html_percentage(self) -> None:
        levels = parse_legacy_html(LEGACY_HTML)
        self.assertEqual(len(levels), 1)
        self.assertEqual(levels[0].color, "black")
        self.assertEqual(levels[0].percent, 21.0)

    def test_legacy_html_without_percent(self) -> None:
        self.assertEqual(parse_legacy_html("<html><body>Готов</body></html>"), [])

    def test_hp_detection(self) -> None:
        self.assertTrue(looks_like_hp("HP LaserJet P2055dn", "HP LaserJet P2055dn"))
        self.assertTrue(looks_like_hp("Hewlett-Packard EWS", ""))
        self.assertFalse(looks_like_hp("KYOCERA ECOSYS M2135dn", "ECOSYS M2135dn"))


class ApplyTests(unittest.TestCase):
    def _supply(self, color: str = "black", kind: str = "toner") -> Supply:
        return Supply(
            idx="1.1",
            description="Black Cartridge HP CF259A",
            type_code=3,
            kind=kind,
            color=color,
            level=-2,
            max_capacity=100,
            percent=None,
            state="unknown",
        )

    def test_apply_single_level(self) -> None:
        supply = self._supply()
        updated = apply_levels([supply], [HpLevel(color="black", percent=21.0)], 15, 5)
        self.assertEqual(updated, 1)
        self.assertEqual(supply.percent, 21.0)
        self.assertEqual(supply.level, 21)
        self.assertEqual(supply.state, "ok")

    def test_apply_low_state(self) -> None:
        supply = self._supply()
        apply_levels([supply], [HpLevel(color="black", percent=4.0)], 15, 5)
        self.assertEqual(supply.state, "critical")

    def test_apply_does_not_touch_known(self) -> None:
        supply = self._supply()
        supply.percent = 50.0
        updated = apply_levels([supply], [HpLevel(color="black", percent=10.0)], 15, 5)
        self.assertEqual(updated, 0)
        self.assertEqual(supply.percent, 50.0)

    def test_apply_colors(self) -> None:
        cyan = self._supply("cyan")
        magenta = self._supply("magenta")
        levels = [
            HpLevel(color="magenta", percent=60.0),
            HpLevel(color="cyan", percent=40.0),
        ]
        updated = apply_levels([cyan, magenta], levels, 15, 5)
        self.assertEqual(updated, 2)
        self.assertEqual(cyan.percent, 40.0)
        self.assertEqual(magenta.percent, 60.0)


class SnmpAuthTests(unittest.TestCase):
    def test_community_v2c(self) -> None:
        auth = SnmpAuth(version="2c", community="public")
        self.assertIsNotNone(auth.auth_data())

    def test_v3_requires_user(self) -> None:
        with self.assertRaises(SnmpError):
            SnmpAuth(version="3", user="").auth_data()

    def test_v3_authpriv_requires_passwords(self) -> None:
        with self.assertRaises(SnmpError):
            SnmpAuth(version="3", user="u", sec_level="authPriv").auth_data()

    def test_v3_bad_protocol(self) -> None:
        creds = SnmpAuth(
            version="3",
            user="u",
            sec_level="authPriv",
            auth_proto="nope",
            auth_pass="password1",
            priv_proto="aes",
            priv_pass="password2",
        )
        with self.assertRaises(SnmpError):
            creds.auth_data()

    def test_v3_authpriv_ok(self) -> None:
        creds = SnmpAuth(
            version="3",
            user="u",
            sec_level="authPriv",
            auth_proto="sha",
            auth_pass="password1",
            priv_proto="aes",
            priv_pass="password2",
        )
        self.assertIsNotNone(creds.auth_data())

    def test_v3_noauthnopriv_ok(self) -> None:
        creds = SnmpAuth(version="3", user="u", sec_level="noAuthNoPriv")
        self.assertIsNotNone(creds.auth_data())


if __name__ == "__main__":
    unittest.main()
