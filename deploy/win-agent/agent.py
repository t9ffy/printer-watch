#!/usr/bin/env python3
"""printerwatch-агент для Windows-ПК с USB-принтерами (issue #3).

Однократный проход (запускается Планировщиком каждые 1-5 минут):

1. Читает новые события журнала
   Microsoft-Windows-PrintService/Operational (Event ID 307 -
   «документ напечатан», в сообщении есть очередь и число страниц).
2. Копит счётчик страниц по очередям в agent_state.json.
3. Отправляет в printerwatch POST /api/ingest
   (счётчик - абсолютное значение, как у SNMP-принтеров).

Зависимости: только стандартная библиотека Python 3.10+
(PowerShell вызывается как подпроцесс).

Конфиг - agent.json рядом со скриптом:

{
  "server": "http://10.1.1.235:8090",
  "token": "",
  "queues": {"HP LaserJet P2035 (USB)": "USB-01"},
  "base": {"USB-01": 0},
  "status_interval": 0
}

- queues: имя очереди Windows -> имя/IP/id принтера в printerwatch;
- base: стартовое значение счётчика (если счётчик уже известен);
- token: PRINTERWATCH_WEB_EDIT_TOKEN сервера, если задан;
- status_interval: как часто (в проходах) прикладывать статус очереди
  (Get-Printer), 0 = никогда.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_NAME = "Microsoft-Windows-PrintService/Operational"
EVENT_ID = 307

# Сообщения журнала зависят от языка Windows - поддерживаем оба.
RE_PRINTED_ON = re.compile(
    r"(?:printed on (.+?) (?:via|through) port"
    r"|был[а]? распечатан[а]? на (.+?) через порт)",
    re.IGNORECASE,
)
RE_PAGES = re.compile(
    r"(?:pages printed|Страниц напечатано|Напечатано страниц)\s*:?\s*(\d+)",
    re.IGNORECASE,
)
PS_UTF8 = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"


def log(message: str) -> None:
    print(f"[printerwatch-agent] {message}", file=sys.stderr)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def run_ps(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", PS_UTF8 + script],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def read_new_events(last_record: int) -> list[dict]:
    """Новые события печати (ID 307) через PowerShell."""
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-WinEvent -FilterHashtable @{LogName='"
        + LOG_NAME
        + "'; Id="
        + str(EVENT_ID)
        + "} -MaxEvents 200 | "
        "Select-Object RecordId, TimeCreated, Message | ConvertTo-Json -Compress"
    )
    proc = run_ps(ps)
    raw = (proc.stdout or "").strip()
    if not raw:
        if proc.returncode != 0 or "not enabled" in (proc.stderr or "").lower():
            log(
                "журнал PrintService/Operational не включён. Выполните (админ):\n"
                "  wevtutil sl " + LOG_NAME + " /e:true"
            )
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    if isinstance(items, dict):
        items = [items]
    return [e for e in items if int(e.get("RecordId") or 0) > last_record]


def read_queue_status() -> dict[str, str]:
    """Статус очередей через Get-Printer: {имя очереди: текст ошибки}."""
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-Printer | Select-Object Name, PrinterStatus, WorkOffline | "
        "ConvertTo-Json -Compress"
    )
    proc = run_ps(ps)
    raw = (proc.stdout or "").strip()
    if not raw:
        return {}
    try:
        items = json.loads(raw)
    except ValueError:
        return {}
    if isinstance(items, dict):
        items = [items]
    # Статусы Get-Printer (enum -> число в JSON) -> русский текст для printerwatch.
    status_map = {
        1: "Приостановлена",
        2: "Ошибка очереди",
        4: "Замятие бумаги",
        5: "Нет бумаги",
        6: "Требуется ручная подача",
        7: "Проблема с бумагой",
        8: "Автономный режим",
        10: "Занят",
        11: "Печать",
        12: "Выходной лоток переполнен",
        13: "Недоступен",
        15: "Обработка",
        17: "Прогрев",
        18: "Мало тонера",
        19: "Нет тонера",
        128: "Недоступен",
        # на случай если PowerShell отдаст имена статусов строкой:
        "PaperOut": "Нет бумаги",
        "Jam": "Замятие бумаги",
        "TonerLow": "Мало тонера",
        "TonerOut": "Нет тонера",
        "Offline": "Автономный режим",
        "NotAvailable": "Недоступен",
        "Error": "Ошибка принтера",
    }
    result: dict[str, str] = {}
    for printer in items:
        name = printer.get("Name")
        if not name:
            continue
        if printer.get("WorkOffline"):
            result[name] = "Работает автономно"
            continue
        raw_status = printer.get("PrinterStatus")
        if raw_status in (None, "Normal", 0, "0"):
            continue
        result[name] = status_map.get(raw_status, f"Состояние: {raw_status}")
    return result


def post_reports(server: str, token: str, reports: list[dict]) -> dict:
    body = json.dumps({"reports": reports}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Edit-Token"] = token
    request = urllib.request.Request(
        server.rstrip("/") + "/api/ingest", data=body, headers=headers
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read())


def main() -> int:
    config = load_json(HERE / "agent.json", {})
    server = config.get("server")
    queues = config.get("queues") or {}
    if not server or not queues:
        log("agent.json: укажите server и queues (имя очереди -> принтер printerwatch)")
        return 2

    state = load_json(
        HERE / "agent_state.json", {"pages": {}, "last_record": 0, "runs": 0}
    )
    state.setdefault("pages", {})
    state.setdefault("last_record", 0)
    state["runs"] = int(state.get("runs", 0)) + 1

    # стартовые значения из конфига
    for ref, base in (config.get("base") or {}).items():
        state["pages"].setdefault(ref, int(base))

    # события печати
    events = read_new_events(int(state["last_record"]))
    changed: set[str] = set()
    for event in sorted(events, key=lambda e: int(e.get("RecordId") or 0)):
        message = event.get("Message") or ""
        match_queue = RE_PRINTED_ON.search(message)
        match_pages = RE_PAGES.search(message)
        if not match_queue or not match_pages:
            continue
        queue_name = (match_queue.group(1) or match_queue.group(2) or "").strip()
        ref = queues.get(queue_name) or queues.get(queue_name.lower())
        if not ref:
            continue
        pages = int(match_pages.group(1))
        state["pages"][ref] = int(state["pages"].get(ref, 0)) + pages
        changed.add(ref)
        state["last_record"] = int(event.get("RecordId") or state["last_record"])

    # статус очередей - по расписанию
    statuses: dict[str, str] = {}
    interval = int(config.get("status_interval", 0))
    if interval and state["runs"] % interval == 0:
        statuses = read_queue_status()

    reports = []
    for ref in changed:
        report = {"printer": ref, "pages": state["pages"][ref]}
        status = statuses.get(next((q for q, r in queues.items() if r == ref), ""), "")
        if status:
            report["status"] = status
        reports.append(report)
    # статус без новых страниц тоже полезен
    for queue_name, status in statuses.items():
        ref = queues.get(queue_name) or queues.get(queue_name.lower())
        if ref and ref not in changed:
            reports.append(
                {"printer": ref, "pages": state["pages"].get(ref, 0), "status": status}
            )

    if reports:
        result = post_reports(server, config.get("token", ""), reports)
        log(f"отправлено: {result.get('applied')}; пропущено: {result.get('skipped')}")
    else:
        log("новых страниц нет")

    save_json(HERE / "agent_state.json", state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
