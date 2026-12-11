"""SNMP-клиент и разбор Printer MIB (RFC 3805)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    get_cmd,
    walk_cmd,
)

from .config import Settings

log = logging.getLogger(__name__)

OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"
OID_SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
OID_HR_PRINTER_STATUS = "1.3.6.1.2.1.25.3.5.1.1.1"
OID_HR_DEVICE_STATUS = "1.3.6.1.2.1.25.3.2.1.5.1"
OID_HR_DEVICE_DESCR = "1.3.6.1.2.1.25.3.2.1.3.1"
OID_PAGE_COUNT = "1.3.6.1.2.1.43.10.2.1.4.1.1"
OID_SERIAL = "1.3.6.1.2.1.43.5.1.1.17.1"

OID_SUPPLY_DESC = "1.3.6.1.2.1.43.11.1.1.6"
OID_SUPPLY_TYPE = "1.3.6.1.2.1.43.11.1.1.5"
OID_SUPPLY_MAX = "1.3.6.1.2.1.43.11.1.1.8"
OID_SUPPLY_LEVEL = "1.3.6.1.2.1.43.11.1.1.9"

OID_ALERT_SEVERITY = "1.3.6.1.2.1.43.18.1.1.2"
OID_ALERT_GROUP = "1.3.6.1.2.1.43.18.1.1.4"
OID_ALERT_CODE = "1.3.6.1.2.1.43.18.1.1.7"
OID_ALERT_DESCRIPTION = "1.3.6.1.2.1.43.18.1.1.8"
OID_ALERT_TIME = "1.3.6.1.2.1.43.18.1.1.9"

SCALARS = {
    "sys_descr": OID_SYS_DESCR,
    "sys_name": OID_SYS_NAME,
    "sys_uptime": OID_SYS_UPTIME,
    "hr_printer_status": OID_HR_PRINTER_STATUS,
    "hr_device_status": OID_HR_DEVICE_STATUS,
    "model": OID_HR_DEVICE_DESCR,
    "page_count": OID_PAGE_COUNT,
    "serial": OID_SERIAL,
}

SUPPLY_TYPES = {
    1: ("other", "прочее"),
    2: ("unknown", "неизвестно"),
    3: ("toner", "тонер"),
    4: ("waste", "отработка"),
    5: ("ink", "чернила"),
    6: ("ink", "чернильный картридж"),
    7: ("ribbon", "лента"),
    8: ("waste", "отработка чернил"),
    9: ("drum", "фотобарабан"),
    10: ("developer", "девелопер"),
    11: ("fuser_oil", "масло печки"),
    12: ("fuser", "печка"),
    13: ("cleaner", "очистка"),
    14: ("transfer", "трансфер"),
}

# Код -> (тип, текст, важность). См. PrtAlertCodeTC (RFC 3805).
ALERT_CODES: dict[int, tuple[str, str, str]] = {
    3: ("cover_open", "Открыта крышка", "warning"),
    7: ("jam", "Замятие бумаги", "critical"),
    8: ("jam", "Замятие бумаги", "critical"),
    501: ("door_open", "Открыта дверца", "warning"),
    807: ("paper_low", "Мало бумаги в лотке", "warning"),
    808: ("paper_empty", "Закончилась бумага в лотке", "warning"),
    901: ("tray_missing", "Отсутствует лоток", "warning"),
    903: ("output_full", "Переполнен выходной лоток", "warning"),
    1002: ("fuser", "Перегрев печки", "critical"),
    1101: ("toner_empty", "Тонер закончился", "critical"),
    1104: ("toner_low", "Тонер почти закончился", "warning"),
    1107: ("waste_low", "Контейнер отработки почти полон", "warning"),
    1109: ("waste_full", "Контейнер отработки полон", "critical"),
    1111: ("drum_low", "Ресурс барабана почти исчерпан", "warning"),
    1112: ("drum_end", "Ресурс барабана исчерпан", "critical"),
    1113: ("developer_low", "Ресурс девелопера почти исчерпан", "warning"),
    1114: ("developer_end", "Ресурс девелопера исчерпан", "critical"),
    1301: ("media_path", "Проблема с трактом подачи бумаги", "warning"),
    1507: ("resource", "Недоступен ресурс интерпретатора", "warning"),
}

STATUS_PRINTER = {
    1: "Другое",
    2: "Неизвестно",
    3: "Ожидание",
    4: "Печать",
    5: "Прогрев",
}
STATUS_DEVICE = {
    1: "Неизвестно",
    2: "Работает",
    3: "Предупреждение",
    4: "Тест",
    5: "Недоступен",
}


class SnmpError(RuntimeError):
    pass


@dataclass(slots=True)
class Supply:
    idx: str
    description: str
    type_code: int | None
    kind: str
    color: str
    level: int | None
    max_capacity: int | None
    percent: float | None
    state: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Alert:
    idx: str
    code: int
    severity: str
    severity_raw: int | None
    group: int | None
    name: str
    message: str
    time: int | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Snapshot:
    ip: str
    online: bool = False
    snmp_ok: bool = False
    status: str = "Нет данных"
    status_code: int | None = None
    page_count: int | None = None
    sys_descr: str = ""
    sys_name: str = ""
    sys_uptime: int | None = None
    model: str = ""
    serial: str = ""
    supplies: list[Supply] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)
    error: str = ""
    tcp_port: int | None = None

    @property
    def is_printer(self) -> bool:
        return bool(self.model or self.page_count is not None or self.supplies)


def decode_octets(value: Any) -> str:
    """Преобразовать OctetString в читаемый текст (включая HP '0x...')."""
    if value is None:
        return ""
    try:
        raw = value.asOctets()
    except AttributeError:
        text = str(value)
        if text.lower().startswith("no such object"):
            return ""
        raw = text.encode("utf-8", errors="replace")
    text = raw.lstrip(b"\x00").strip()
    if text[:2].lower() == b"0x" and len(text) > 2:
        hex_part = re.sub(rb"[^0-9a-fA-F]", b"", text[2:])
        if hex_part and len(hex_part) % 2 == 0:
            try:
                text = bytes.fromhex(hex_part.decode("ascii"))
            except ValueError:
                pass
    for encoding in ("utf-8", "cp1251"):
        try:
            decoded = text.decode(encoding).strip("\x00 \t\r\n")
            if decoded and "\ufffd" not in decoded:
                return decoded
        except UnicodeDecodeError:
            continue
    return text.decode("utf-8", errors="replace").strip("\x00 \t\r\n")


def detect_color(description: str) -> str:
    low = (description or "").lower()
    if any(x in low for x in ("waste", "отработ", "отраб")):
        return "waste"
    if any(x in low for x in ("drum", "opc", "барабан", "фотобарабан")):
        return "drum"
    if any(x in low for x in ("fuser", "печк", "печка")):
        return "fuser"
    if any(x in low for x in ("developer", "девелоп")):
        return "developer"
    if any(x in low for x in ("cyan", "голуб", "синий")):
        return "cyan"
    if any(x in low for x in ("magenta", "пурпур", "красн")):
        return "magenta"
    if any(x in low for x in ("yellow", "желт")):
        return "yellow"
    if any(x in low for x in ("black", "черн", "чёрн", "bk")):
        return "black"
    # TK-5230C / TK-5230M / TK-5230Y / TK-5230K
    match = re.search(r"\d([cmyk])$", low.strip())
    if match:
        return {"c": "cyan", "m": "magenta", "y": "yellow", "k": "black"}[
            match.group(1)
        ]
    return ""


def supply_state(
    level: int | None,
    percent: float | None,
    kind: str,
    low_warn: float = 15.0,
    low_crit: float = 5.0,
) -> str:
    if kind == "waste":
        return "ok"
    if level is None:
        return "unknown"
    if level < 0:
        return "unknown"
    if percent is None:
        return "ok" if level > 0 else "empty"
    if percent <= low_crit:
        return "critical"
    if percent <= low_warn:
        return "low"
    return "ok"


def build_supplies(
    descriptions: dict[str, Any],
    types: dict[str, Any],
    maxes: dict[str, Any],
    levels: dict[str, Any],
    low_warn: float = 15.0,
    low_crit: float = 5.0,
) -> list[Supply]:
    supplies: list[Supply] = []
    for idx in sorted(levels, key=_natural_key):
        description = decode_octets(descriptions.get(idx, ""))
        type_code = _to_int(types.get(idx))
        kind, _ = SUPPLY_TYPES.get(type_code or 0, ("", ""))
        color = detect_color(description)
        level = _to_int(levels.get(idx))
        max_capacity = _to_int(maxes.get(idx))
        if max_capacity is not None and max_capacity < 0:
            max_capacity = None
        percent: float | None = None
        if level is not None and level >= 0:
            if max_capacity and max_capacity > 0:
                percent = round(level * 100.0 / max_capacity, 1)
            elif (
                max_capacity == 100
                and 0 <= level <= 100
                or 0 <= level <= 100
                and (kind in ("other", "") and not max_capacity)
            ):
                percent = float(level)
        state = supply_state(level, percent, kind, low_warn, low_crit)
        supplies.append(
            Supply(
                idx=idx,
                description=description,
                type_code=type_code,
                kind=kind,
                color=color,
                level=level,
                max_capacity=max_capacity,
                percent=percent,
                state=state,
            )
        )
    return supplies


def build_alerts(
    severities: dict[str, Any],
    groups: dict[str, Any],
    codes: dict[str, Any],
    descriptions: dict[str, Any],
    times: dict[str, Any],
) -> list[Alert]:
    alerts: list[Alert] = []
    seen_codes: set[int] = set()
    for idx in sorted(codes, key=_natural_key):
        code = _to_int(codes.get(idx))
        if code is None or code in seen_codes or code not in ALERT_CODES:
            continue
        seen_codes.add(code)
        name, message, severity = ALERT_CODES[code]
        custom = decode_octets(descriptions.get(idx, ""))
        # Некоторые принтеры (HP) кладут в prtAlertDescription числовой код,
        # а не текст — такие значения не показываем.
        if custom and not custom.isdigit() and any(ch.isalpha() for ch in custom):
            message = custom
        alerts.append(
            Alert(
                idx=idx,
                code=code,
                severity=severity,
                severity_raw=_to_int(severities.get(idx)),
                group=_to_int(groups.get(idx)),
                name=name,
                message=message,
                time=_to_int(times.get(idx)),
            )
        )
    return alerts


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
        if not text or text.lower().startswith("no such"):
            return None
        return int(text)
    except (TypeError, ValueError):
        return None


def _natural_key(value: str) -> tuple[Any, ...]:
    return tuple(
        int(part) if part.isdigit() else part for part in re.split(r"(\d+)", value)
    )


class SnmpClient:
    def __init__(self, settings: Settings, engine: SnmpEngine | None = None):
        self.settings = settings
        self.engine = engine or SnmpEngine()

    async def collect(self, printer: dict[str, Any]) -> Snapshot:
        ip = str(printer["ip"])
        community = str(printer["community"] or self.settings.snmp_community)
        version = 0 if str(printer["snmp_version"]).strip() == "1" else 1
        snap = Snapshot(ip=ip)
        try:
            values = await self._get_many(
                ip, community, version, list(SCALARS.values())
            )
        except SnmpError as exc:
            snap.error = str(exc)
            return snap
        if not values or all(value is None for value in values):
            snap.error = "Нет данных SNMP"
            return snap

        by_oid = {oid: value for oid, value in zip(SCALARS.values(), values)}
        snap.sys_descr = decode_octets(by_oid.get(OID_SYS_DESCR))
        snap.sys_name = decode_octets(by_oid.get(OID_SYS_NAME))
        snap.sys_uptime = _to_int(by_oid.get(OID_SYS_UPTIME))
        snap.model = decode_octets(by_oid.get(OID_HR_DEVICE_DESCR))
        snap.serial = decode_octets(by_oid.get(OID_SERIAL))
        snap.page_count = _to_int(by_oid.get(OID_PAGE_COUNT))
        snap.status_code = _to_int(by_oid.get(OID_HR_PRINTER_STATUS))
        device_status = _to_int(by_oid.get(OID_HR_DEVICE_STATUS))
        snap.status = _status_text(snap.status_code, device_status)

        # Старые принтеры (HP P2055) теряют часть ответов, если слать много
        # walk-запросов одновременно, поэтому таблицы обходим последовательно.
        descriptions = await self._safe_walk(ip, community, version, OID_SUPPLY_DESC)
        types = await self._safe_walk(ip, community, version, OID_SUPPLY_TYPE)
        maxes = await self._safe_walk(ip, community, version, OID_SUPPLY_MAX)
        levels = await self._safe_walk(ip, community, version, OID_SUPPLY_LEVEL)
        severities = await self._safe_walk(ip, community, version, OID_ALERT_SEVERITY)
        groups = await self._safe_walk(ip, community, version, OID_ALERT_GROUP)
        codes = await self._safe_walk(ip, community, version, OID_ALERT_CODE)
        alert_descriptions = await self._safe_walk(
            ip, community, version, OID_ALERT_DESCRIPTION
        )
        times: dict[str, Any] = {}

        snap.supplies = build_supplies(
            descriptions,
            types,
            maxes,
            levels,
            self.settings.low_warn,
            self.settings.low_crit,
        )
        snap.alerts = build_alerts(severities, groups, codes, alert_descriptions, times)
        snap.snmp_ok = True
        snap.online = True
        if not snap.is_printer and not snap.supplies:
            # Устройство ответило по SNMP, но это не принтер (коммутатор/роутер)
            snap.snmp_ok = False
            snap.online = True
            snap.status = "Не принтер (нет Printer MIB)"
        return snap

    async def get_probe(self, ip: str, community: str = "public") -> dict[str, Any]:
        """Быстрая проверка: вернуть sysDescr/модель/серийник/счётчик или пусто."""
        try:
            values = await self._get_many(
                ip,
                community,
                1,
                [
                    OID_SYS_DESCR,
                    OID_SYS_NAME,
                    OID_HR_DEVICE_DESCR,
                    OID_SERIAL,
                    OID_PAGE_COUNT,
                ],
                timeout=0.8,
                retries=0,
            )
        except SnmpError:
            return {}
        return {
            "sys_descr": decode_octets(values[0]),
            "sys_name": decode_octets(values[1]),
            "model": decode_octets(values[2]),
            "serial": decode_octets(values[3]),
            "page_count": _to_int(values[4]),
        }

    async def _get_many(
        self,
        ip: str,
        community: str,
        version: int,
        oids: list[str],
        timeout: float | None = None,
        retries: int | None = None,
    ) -> list[Any]:
        target = await UdpTransportTarget.create(
            (ip, 161),
            timeout=timeout if timeout is not None else self.settings.snmp_timeout,
            retries=retries if retries is not None else self.settings.snmp_retries,
        )
        auth = CommunityData(community, mpModel=version)
        try:
            error_indication, error_status, _, var_binds = await get_cmd(
                self.engine,
                auth,
                target,
                ContextData(),
                *[ObjectType(ObjectIdentity(oid)) for oid in oids],
                lookupMib=False,
            )
        except Exception as exc:  # pysnmp иногда кидает свои исключения
            raise SnmpError(str(exc)) from exc
        if error_indication:
            raise SnmpError(str(error_indication))
        if error_status:
            if len(oids) == 1:
                return [None]
            # Один неподдерживаемый OID не должен ломать весь опрос: добираем по одному.
            results: list[Any] = []
            for oid in oids:
                try:
                    single = await self._get_many(
                        ip, community, version, [oid], timeout=timeout, retries=retries
                    )
                    results.append(single[0])
                except SnmpError:
                    results.append(None)
            return results
        return [vb[1] for vb in var_binds]

    async def _safe_walk(
        self, ip: str, community: str, version: int, oid: str
    ) -> dict[str, Any]:
        try:
            return await self._walk(ip, community, version, oid)
        except SnmpError as exc:
            log.debug("SNMP walk %s на %s: %s", oid, ip, exc)
            return {}

    async def _walk(
        self, ip: str, community: str, version: int, oid: str
    ) -> dict[str, Any]:
        target = await UdpTransportTarget.create(
            (ip, 161),
            timeout=self.settings.snmp_timeout,
            retries=self.settings.snmp_retries,
        )
        auth = CommunityData(community, mpModel=version)
        result: dict[str, Any] = {}
        try:
            async for error_indication, error_status, _, var_binds in walk_cmd(
                self.engine,
                auth,
                target,
                ContextData(),
                ObjectType(ObjectIdentity(oid)),
                lookupMib=False,
                lexicographicMode=False,
            ):
                if error_indication:
                    raise SnmpError(str(error_indication))
                if error_status:
                    break
                for vb in var_binds:
                    full_oid = str(vb[0])
                    if not full_oid.startswith(oid + "."):
                        continue
                    result[full_oid[len(oid) + 1 :]] = vb[1]
        except SnmpError:
            raise
        except Exception as exc:
            raise SnmpError(str(exc)) from exc
        return result


def _status_text(printer_status: int | None, device_status: int | None) -> str:
    if device_status == 5:
        return "Недоступен"
    if printer_status == 4:
        return "Печать"
    if printer_status == 5:
        return "Прогрев"
    if printer_status == 3:
        return "Ожидание"
    if device_status == 3:
        return "Предупреждение"
    if device_status == 4:
        return "Тест"
    return "Неизвестно"


async def tcp_probe(
    host: str, ports: tuple[int, ...] = (9100, 631, 80, 443, 515), timeout: float = 2.0
) -> tuple[bool, int | None]:
    async def try_port(port: int) -> int | None:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout
            )
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return port
        except (TimeoutError, OSError):
            return None

    results = await asyncio.gather(*(try_port(port) for port in ports))
    for port in results:
        if port:
            return True, port
    return False, None
