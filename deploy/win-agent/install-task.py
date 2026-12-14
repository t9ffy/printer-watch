"""Регистрация задачи Планировщика Windows: printerwatch-agent каждую минуту.

Запуск: python install-task.py   (можно без прав администратора — задача
будет от текущего пользователя и остановится при выходе из системы).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASK = "printerwatch-agent"


def main() -> int:
    python = sys.executable
    script = HERE / "agent.py"
    action = f'"{python}" "{script}"'
    result = subprocess.run(
        [
            "schtasks",
            "/Create",
            "/TN",
            TASK,
            "/SC",
            "MINUTE",
            "/MO",
            "1",
            "/TR",
            action,
            "/F",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print("Не удалось создать задачу:", result.stderr or result.stdout)
        return 1
    print(f"Задача {TASK} создана: запуск каждую минуту.")
    print("Запустить немедленно:")
    print(f'  schtasks /Run /TN "{TASK}"')
    print("Удалить:")
    print(f'  schtasks /Delete /TN "{TASK}" /F')
    return 0


if __name__ == "__main__":
    sys.exit(main())
