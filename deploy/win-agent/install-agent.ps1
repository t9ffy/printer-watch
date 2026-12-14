#!/usr/bin/env powershell
<#
install-agent.ps1 — установка printerwatch-агента на ПК с USB-принтером.

Всё в одном файле: agent.py зашит внутрь скрипта. Скопируйте файл на ПК
и запустите:

    powershell -ExecutionPolicy Bypass -File .\install-agent.ps1

Или без вопросов, всеми параметрами:

    powershell -ExecutionPolicy Bypass -File .\install-agent.ps1 `
        -Queue "HP LaserJet P2035" -Ref USB-01 -Base 5000

Скрипт:
  1. проверяет доступность сервера printerwatch;
  2. проверяет/ставит Python (winget, user-scope, без админа);
  3. включает журнал печати (один раз, попросит UAC — «Да»);
  4. помогает выбрать очередь принтера из списка;
  5. пишет agent.py + agent.json в C:\printerwatch-agent;
  6. запускает агента (первый прогон);
  7. предлагает напечатать тестовую страницу для проверки;
  8. регистрирует задачу Планировщика (каждую минуту).

Параметры:
  -Server     адрес printerwatch (по умолчанию http://10.1.1.235:8090)
  -Queue      имя очереди Windows (иначе покажем список для выбора)
  -Ref        референс принтера в printerwatch (USB-01 и т.п., иначе спросим)
  -Base       текущий счётчик страниц принтера (по умолчанию 0)
  -Token      PRINTERWATCH_WEB_EDIT_TOKEN сервера, если задан
  -InstallDir куда ставить (по умолчанию C:\printerwatch-agent)
  -NoTestPage не печатать тестовую страницу
  -NoTask     не регистрировать задачу Планировщика
#>

param(
    [string]$Server = "http://10.1.1.235:8090",
    [string]$Queue = "",
    [string]$Ref = "",
    [int]$Base = 0,
    [string]$Token = "",
    [string]$InstallDir = "C:\printerwatch-agent",
    [switch]$NoTestPage,
    [switch]$NoTask
)

$ErrorActionPreference = "Continue"
$TASK = "printerwatch-agent"

# UTF-8 в консоли, чтобы русский текст не превращался в кракозябры
chcp 65001 > $null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# ============================================================================
# agent.py — зашит ниже (менять вместе с deploy/win-agent/agent.py в репо).
# Определён до первого использования — PowerShell читает файл сверху вниз.
# ============================================================================
$AGENT_PY = @'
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
        result[name] = status_map.get(
            raw_status, f"Состояние: {raw_status}"
        )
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

    state = load_json(HERE / "agent_state.json", {"pages": {}, "last_record": 0, "runs": 0})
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
        status = statuses.get(
            next((q for q, r in queues.items() if r == ref), ""), ""
        )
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
'@

function Write-Step($msg)  { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Write-Ok($msg)    { Write-Host "    $msg" -ForegroundColor Green }
function Write-Warn2($msg) { Write-Host "    $msg" -ForegroundColor Yellow }
function Die($msg)         { Write-Host "`n[ОШИБКА] $msg" -ForegroundColor Red; exit 1 }

Write-Host "=== Установка printerwatch-агента ===" -ForegroundColor Magenta

# --- 1. Сервер доступен? ---
Write-Step "Проверяю сервер $Server"
try {
    $resp = Invoke-WebRequest -Uri "$Server/api/status" -TimeoutSec 5 -UseBasicParsing
    if ($resp.StatusCode -eq 200) { Write-Ok "сервер доступен" } else { Die "сервер ответил $($resp.StatusCode)" }
} catch {
    Die "сервер недоступен: $($_.Exception.Message). Проверьте сеть/адрес (-Server)."
}

# --- 2. Python ---
Write-Step "Проверяю Python"
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Warn2 "Python не найден, ставлю через winget (без прав админа)..."
    winget install --id Python.Python.3.12 -e --scope user `
        --accept-source-agreements --accept-package-agreements
    # обновляем PATH текущей сессии
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
    $py = Get-Command python -ErrorAction SilentlyContinue
}
if (-not $py) {
    Die "Python не установился. Поставьте вручную с python.org (галка 'Add to PATH') и перезапустите скрипт."
}
$pyVersion = (python --version 2>$null | Out-String).Trim()
Write-Ok "Python: $pyVersion"

# --- 3. Журнал печати ---
Write-Step "Включаю журнал печати (Microsoft-Windows-PrintService/Operational)"
$null = wevtutil sl Microsoft-Windows-PrintService/Operational /e:true 2>$null
$gl = wevtutil gl Microsoft-Windows-PrintService/Operational 2>$null
if (-not ($gl | Select-String "enabled: true")) {
    Write-Warn2 "нужны права администратора — сейчас появится UAC, нажмите 'Да'"
    Start-Process wevtutil `
        -ArgumentList "sl", "Microsoft-Windows-PrintService/Operational", "/e:true" `
        -Verb RunAs -Wait
    $gl = wevtutil gl Microsoft-Windows-PrintService/Operational 2>$null
}
if ($gl | Select-String "enabled: true") { Write-Ok "журнал включён" }
else { Die "не удалось включить журнал печати (нет прав?)" }

# --- 4. Очередь принтера ---
$printers = Get-Printer | Select-Object Name, PortName
if (-not $Queue) {
    Write-Step "Выберите очередь USB-принтера"
    $i = 1
    foreach ($p in $printers) {
        $mark = if ($p.PortName -like "USB*") { "  <-- USB-порт" } else { "" }
        Write-Host ("  [{0}] {1}  (порт {2}){3}" -f $i, $p.Name, $p.PortName, $mark)
        $i++
    }
    $pick = Read-Host "Номер очереди (1-$($printers.Count))"
    if ($pick -match "^\d+$" -and [int]$pick -ge 1 -and [int]$pick -le $printers.Count) {
        $Queue = $printers[[int]$pick - 1].Name
    } else {
        $Queue = $pick
    }
    if (-not $Queue) { Die "очередь не выбрана" }
}
$exists = $printers | Where-Object { $_.Name -eq $Queue }
if (-not $exists) { Die "очередь '$Queue' не найдена. Проверьте имя (Get-Printer)." }
Write-Ok "очередь: $Queue"

# --- 5. Референс в printerwatch ---
if (-not $Ref) {
    Write-Host ""
    Write-Host "Референс принтера в printerwatch — это USB-01 ... USB-15 или имя/ip из системы."
    $Ref = Read-Host "Введите референс (например USB-01)"
    if (-not $Ref) { Die "референс не указан" }
}
Write-Ok "printerwatch: $Ref"

# --- 6. Пишем файлы ---
Write-Step "Устанавливаю в $InstallDir"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText("$InstallDir\agent.py", $AGENT_PY, $utf8NoBom)

$cfg = [ordered]@{
    server = $Server
    token = $Token
    queues = [ordered]@{ $Queue = $Ref }
    base = [ordered]@{ $Ref = $Base }
    status_interval = 5
}
$cfgJson = $cfg | ConvertTo-Json -Depth 5
[IO.File]::WriteAllText("$InstallDir\agent.json", $cfgJson, $utf8NoBom)
Write-Ok "agent.py ($([math]::Round($AGENT_PY.Length / 1KB, 1)) КБ) + agent.json записаны"
Write-Host "--- agent.json:"
Write-Host $cfgJson

# --- 7. Первый прогон ---
Write-Step "Пробный запуск агента"
& python "$InstallDir\agent.py"
Write-Ok "агент отработал (см. вывод выше)"

# --- 8. Тестовая страница ---
if (-not $NoTestPage) {
    Write-Host ""
    $answer = Read-Host "Напечатать тестовую страницу для полной проверки? (Y/n)"
    if ($answer -eq "" -or $answer -match "^[дДyY]") {
        Write-Step "Печатаю тестовую страницу через '$Queue'"
        rundll32 printui.dll,PrintUIEntry /k /n "$Queue"
        Start-Sleep -Seconds 10
        Write-Host "--- агент:"
        & python "$InstallDir\agent.py"
    }
}

# --- 9. Задача Планировщика ---
if (-not $NoTask) {
    Write-Step "Регистрирую задачу Планировщика '$TASK' (каждую минуту)"
    # pythonw — без всплывающих окон
    $pythonw = Join-Path (Split-Path $py.Source) "pythonw.exe"
    $exe = if (Test-Path $pythonw) { $pythonw } else { $py.Source }
    $action = '"' + $exe + '" "' + "$InstallDir\agent.py" + '"'
    schtasks /Create /TN $TASK /SC MINUTE /MO 1 /TR $action /F | Out-Null
    if ($LASTEXITCODE -ne 0) { Die "schtasks не создал задачу" }
    schtasks /Run /TN $TASK | Out-Null
    Write-Ok "задача создана и запущена"
}

# --- Итог ---
Write-Host "`n=== Готово ===" -ForegroundColor Magenta
Write-Host "Установлено:  $InstallDir"
Write-Host "Очередь:      $Queue  ->  $Ref (сервер $Server)"
Write-Host ""
Write-Host "Управление задачей:"
Write-Host ("  запустить сейчас:  schtasks /Run /TN " + $TASK)
Write-Host ("  удалить:           schtasks /Delete /TN " + $TASK + " /F")
Write-Host "Проверка на сервере:  printerwatch printer $Ref  (или /printer@... $Ref в Telegram)"
Write-Host ""
