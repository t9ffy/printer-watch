# AGENTS.md — printer-watch

Мониторинг сетевых принтеров: SNMP-опрос, статусы и уровни расходников, события,
учёт картриджей, уведомления в Telegram, web UI и приём данных от Windows-агента.

## Стек и структура

- Python >= 3.11, пакет `printerwatch/` (`cli`, `config`, `db`, `snmp`, `hpweb`, `webui`, бот).
- `config/` — примеры конфигов (`printers.example.yaml`, `cartridges.yaml`); реальный парк не в git.
- `tests/` — pytest-тесты (SNMP/Telegram замоканы).
- `deploy/` — Docker/systemd/примеры переменных окружения.
- `README.md` — основная документация на английском; `README.ru.md` — русская версия для внутреннего использования, держать синхронно.
- Ветка `main`, remote `origin` — GitHub.

## Команды (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python -m printerwatch init
.\.venv\Scripts\python -m printerwatch poll
```

Запуск сервиса: `python -m printerwatch run` (или `web`, `bot`, `status`, `digest`).

## Правила

- `.env`, `config/printers.yaml`, `config/cartridges.yaml`, `data/` не коммитить —
  это внутренние данные и секреты. При изменении настроек обновлять `.example`-файлы.
- Не менять реальные конфиги/БД без необходимости; для проверок использовать временные файлы.
- Сетевые принтеры доступны в подсети `10.1.1.0/24` (опрос может быть медленным).
- Документацию и сообщения пользователю писать на русском; код и имена — по стилю проекта.
