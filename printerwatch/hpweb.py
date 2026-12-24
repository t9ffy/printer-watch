"""Уровни расходников HP через встроенный веб-сервер (LEDM XML и старая EWS).

Стандартный Printer MIB на части HP (P2055, M428/M404 и др.) отдаёт
prtMarkerSuppliesLevel = -2 («unknown»). Реальный процент при этом есть:

* у новых моделей (LaserJet Pro/Enterprise) — в LEDM-ресурсе
  ``/DevMgmt/ConsumableConfigDyn.xml`` (элемент
  ``ConsumablePercentageLevelRemaining``; у заправленных/неоригинальных
  картриджей HP процент не публикует);
* у старых моделей (P2055/P2035 и т.п.) — на странице
  ``/hp/device/supply_status.htm`` (и ``/hp/device/index.htm``).
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

LEDM_PATH = "/DevMgmt/ConsumableConfigDyn.xml"
LEGACY_PATHS = ("/hp/device/supply_status.htm", "/hp/device/index.htm")

LABEL_COLORS = {"K": "black", "C": "cyan", "M": "magenta", "Y": "yellow"}

_HP_HINTS = ("hewlett", "laserjet", "officejet", "deskjet", "hp ", "hp\n", "hp\t")


@dataclass(slots=True)
class HpLevel:
    color: str
    percent: float
    label: str = ""
    refilled: bool = False


def looks_like_hp(*texts: str) -> bool:
    hay = " ".join(t for t in texts if t).lower()
    if not hay:
        return False
    return any(hint in hay for hint in _HP_HINTS) or hay.startswith("hp")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def _child_text(elem: ET.Element, name: str) -> str:
    child = _child(elem, name)
    if child is None:
        return ""
    return (child.text or "").strip()


def parse_consumable_xml(text: str) -> list[HpLevel]:
    """Разобрать LEDM ``ConsumableConfigDyn.xml``."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    levels: list[HpLevel] = []
    for elem in root.iter():
        if _local(elem.tag) != "ConsumableInfo":
            continue
        pct_text = _child_text(elem, "ConsumablePercentageLevelRemaining")
        if not pct_text:
            continue
        try:
            pct = float(pct_text.replace(",", "."))
        except ValueError:
            continue
        if not 0 <= pct <= 100:
            continue
        from .snmp import detect_color

        label_code = _child_text(elem, "ConsumableLabelCode").upper()
        color = LABEL_COLORS.get(label_code, "")
        family = _child_text(elem, "ConsumableFamilyName")
        product = _child_text(elem, "ProductNumber")
        type_enum = _child_text(elem, "ConsumableTypeEnum").lower()
        if type_enum and type_enum not in ("toner", "ink", "inkjet"):
            continue
        if not color:
            color = detect_color(family) or detect_color(product)
        if not color and "black" in (family + product).lower():
            color = "black"
        state = _child(elem, "ConsumableLifeState")
        refilled = False
        if state is not None:
            refilled = _child_text(state, "IsRefilled").lower() == "true"
        levels.append(
            HpLevel(
                color=color,
                percent=pct,
                label=product or family,
                refilled=refilled,
            )
        )
    return levels


_PERCENT_CELL = re.compile(r"(?is)<td[^>]*>\s*(\d{1,3})\s*%\s*</td>")
_IMG_COLOR = re.compile(r"(?i)(black|cyan|magenta|yellow)[^\"']*\.gif")


def parse_legacy_html(text: str) -> list[HpLevel]:
    """Разобрать старую EWS HP (P2055/P2035): ячейки вида ``<td>21%</td>``."""
    if "%" not in text:
        return []
    from .snmp import detect_color

    levels: list[HpLevel] = []
    seen: set[str] = set()
    for match in _PERCENT_CELL.finditer(text):
        pct = int(match.group(1))
        if not 0 <= pct <= 100:
            continue
        row_start = text.rfind("<tr", 0, match.start())
        chunk = text[max(row_start, 0) : match.start()]
        plain = re.sub(r"(?is)<script.*?</script>|<style.*?</style>", " ", chunk)
        plain = re.sub(r"<[^>]+>", " ", plain)
        color = detect_color(plain)
        if not color:
            img = _IMG_COLOR.search(chunk)
            if img:
                color = img.group(1).lower()
        key = color or f"idx{len(levels)}"
        if key in seen:
            continue
        seen.add(key)
        levels.append(HpLevel(color=color, percent=float(pct)))
    return levels


def apply_levels(
    supplies: list[Any],
    levels: list[HpLevel],
    low_warn: float = 15.0,
    low_crit: float = 5.0,
) -> int:
    """Заполнить неизвестные уровни тонера/чернил из данных HP. Вернуть число правок."""
    from .snmp import supply_state

    todo = [s for s in supplies if s.kind in ("toner", "ink") and s.percent is None]
    if not levels or not todo:
        return 0
    updated = 0
    used: set[int] = set()
    for supply in todo:
        idx: int | None = None
        for i, level in enumerate(levels):
            if i in used:
                continue
            if level.color and supply.color and level.color == supply.color:
                idx = i
                break
        if idx is None and len(levels) == 1 and 0 not in used:
            only = levels[0]
            if not only.color or not supply.color or only.color == supply.color:
                idx = 0
        if idx is None:
            continue
        level = levels[idx]
        used.add(idx)
        supply.level = round(level.percent)
        supply.max_capacity = 100
        supply.percent = float(level.percent)
        supply.state = supply_state(supply.level, supply.percent, supply.kind, low_warn, low_crit)
        if level.label and not supply.description:
            supply.description = level.label
        updated += 1
    return updated


async def fetch_levels(ip: str, timeout: float = 2.0) -> list[HpLevel]:
    """Спросить уровни у веб-сервера принтера. Ошибки сети не считаются проблемой."""
    headers = {"User-Agent": "printerwatch/1.0"}
    try:
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=True, headers=headers
        ) as client:
            for path in (LEDM_PATH, *LEGACY_PATHS):
                try:
                    response = await client.get(f"http://{ip}{path}")
                except httpx.HTTPError as exc:
                    log.debug("HP web %s%s: %s", ip, path, exc)
                    return []
                if response.status_code != 200 or not response.text:
                    continue
                if path == LEDM_PATH:
                    levels = parse_consumable_xml(response.text)
                else:
                    levels = parse_legacy_html(response.text)
                if levels:
                    return levels
    except Exception as exc:  # noqa: BLE001 — веб принтера не должен ломать опрос
        log.debug("HP web %s: %s", ip, exc)
    return []
