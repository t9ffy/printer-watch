"""CLI printerwatch."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import yaml

from . import db, discover, inventory, poll, report, web
from .config import Settings
from .notify import Notifier, TelegramClient, TelegramError
from .service import run_cli

log = logging.getLogger(__name__)


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    if getattr(args, "db", None):
        settings.db_path = Path(args.db).expanduser()
    return settings


def _init(settings: Settings) -> None:
    db.init_db(settings)
    with db.session(settings) as conn:
        count = inventory.load_catalog(conn, settings.cartridges_config)
    if settings.printers_config.exists():
        data = (
            yaml.safe_load(settings.printers_config.read_text(encoding="utf-8-sig"))
            or {}
        )
        items = data.get("printers") or []
        with db.session(settings) as conn:
            for item in items:
                if not str(item.get("ip", "")).strip():
                    continue
                db.upsert_printer(
                    conn,
                    ip=str(item["ip"]).strip(),
                    name=str(item.get("name") or item["ip"]).strip(),
                    location=str(item.get("location", "")),
                    model=str(item.get("model", "")),
                    serial=str(item.get("serial", "")),
                    community=str(item.get("community", settings.snmp_community)),
                    snmp_version=str(item.get("snmp_version", "2c")),
                    connection=str(item.get("connection", "network")),
                    monitor=bool(item.get("monitor", True)),
                    notes=str(item.get("notes", "")),
                    enabled=bool(item.get("enabled", True)),
                )
                printer = db.get_printer(conn, str(item["ip"]).strip())
                if not printer:
                    continue
                for installed in item.get("installed", []) or []:
                    if isinstance(installed, str):
                        installed = {"model": installed}
                    model = str(installed.get("model", "")).strip()
                    if not model:
                        continue
                    inventory.seed_install(
                        conn,
                        printer,
                        model,
                        color=str(installed.get("color", "black")),
                        notes=str(installed.get("notes", "первичная ревизия Oct 2025")),
                    )
        print(f"Импортировано принтеров: {len(items)}")
    else:
        print(f"Конфиг принтеров не найден: {settings.printers_config}")
    print(f"Каталог расходников: {count} моделей")
    print(f"База: {settings.db_path}")


def _parse_date(settings: Settings, value: str | None) -> str | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=settings.tz)
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def cmd_init(args: argparse.Namespace) -> int:
    _init(_settings(args))
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    found = asyncio.run(
        discover.scan_subnet(settings, args.subnet, concurrency=args.concurrency)
    )
    shown = found if args.all else [item for item in found if item["is_printer"]]
    print(f"Найдено устройств, ответивших по SNMP: {len(found)}")
    print(discover.format_found(shown))
    if args.yaml:
        print("\n" + discover.yaml_snippet(found))
    if args.add:
        added = discover.add_found(settings, found)
        print(f"\nДобавлено/обновлено принтеров: {added}")
    return 0


def cmd_poll(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    refs = [args.printer] if args.printer else None
    asyncio.run(poll.poll_all(settings, refs=refs))
    print(report.status_text(settings))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    if args.json:
        rows = report.status_rows(settings)
        payload = {
            "summary": report.summary(settings),
            "printers": [
                {
                    "printer": item["printer"],
                    "snapshot": item["snapshot"],
                    "min_toner": item["min_toner"],
                    "supplies": item["supplies"],
                }
                for item in rows
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        print(report.status_text(settings))
    return 0


def cmd_printer(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    if args.name or args.location is not None:
        with db.session(settings) as conn:
            printer = db.get_printer(conn, args.ref)
            if not printer:
                raise inventory.InventoryError(f"Принтер «{args.ref}» не найден")
            db.update_printer_meta(
                conn, int(printer["id"]), name=args.name, location=args.location
            )
    print(report.printer_detail(settings, args.ref))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    print(report.report_text(settings, args.days))
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    print(report.events_text(settings, only_open=args.open, limit=args.limit))
    return 0


def cmd_stock(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    with db.session(settings) as conn:
        if args.action == "list":
            print(report.stock_text(settings))
        elif args.action == "moves":
            rows = inventory.stock_moves(conn, args.limit)
            if not rows:
                print("Движений склада нет")
                return 0
            for row in rows:
                sign = "+" if row["qty"] > 0 else ""
                where = f" → {row['printer_ip']}" if row["printer_ip"] else ""
                print(
                    f"{report.fmt_ts(settings, row['ts'])} {row['model']:<16} "
                    f"{sign}{row['qty']:>3} {row['reason']}{where} {row['note']}"
                )
        elif args.action in ("add", "remove", "set"):
            qty = int(args.qty)
            if args.action == "add":
                row = inventory.add_stock(conn, args.model, abs(qty), note=args.note)
            elif args.action == "remove":
                row = inventory.add_stock(
                    conn, args.model, -abs(qty), reason="writeoff", note=args.note
                )
            else:
                row = inventory.set_stock(conn, args.model, qty, note=args.note)
            print(f"{row['model']}: остаток {row['stock_qty']} шт.")
        elif args.action == "min":
            cart = inventory.find_cartridge(conn, args.model)
            if not cart:
                raise inventory.InventoryError(f"Картридж {args.model} не найден")
            with conn:
                conn.execute(
                    "UPDATE cartridges SET min_stock=?, updated_at=? WHERE id=?",
                    (int(args.qty), db.utc_now_iso(), cart["id"]),
                )
            print(f"{cart['model']}: минимальный остаток {args.qty} шт.")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    with db.session(settings) as conn:
        printer = db.get_printer(conn, args.ref)
        if not printer:
            raise inventory.InventoryError(f"Принтер «{args.ref}» не найден")
        row = inventory.install(
            conn,
            printer,
            args.model,
            installed_at=_parse_date(settings, args.date),
            consume_stock=not args.no_stock,
            notes=args.note,
        )
        cartridge = inventory.find_cartridge(conn, args.model)
        print(f"Установлен {row['model']} на {printer['ip']} ({printer['name']})")
        print(
            f"Счётчик на момент установки: "
            f"{row['pages_at_install'] if row['pages_at_install'] is not None else '—'}"
        )
        if cartridge:
            print(f"Остаток на складе: {cartridge['stock_qty']} шт.")
    return 0


def cmd_replace(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    with db.session(settings) as conn:
        printer = db.get_printer(conn, args.ref)
        if not printer:
            raise inventory.InventoryError(f"Принтер «{args.ref}» не найден")
        old, new = inventory.replace(
            conn, printer, args.model, consume_stock=not args.no_stock, notes=args.note
        )
        used = None
        if old["pages_at_remove"] is not None and old["pages_at_install"] is not None:
            used = int(old["pages_at_remove"]) - int(old["pages_at_install"])
        print(f"Заменён {old['model']} → {new['model']} на {printer['ip']}")
        print(f"Напечатано на старом: {used if used is not None else '—'} стр.")
        cartridge = inventory.find_cartridge(conn, args.model)
        if cartridge:
            print(f"Остаток на складе: {cartridge['stock_qty']} шт.")
    return 0


def cmd_pages(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    with db.session(settings) as conn:
        printer = db.get_printer(conn, args.ref)
        if not printer:
            raise inventory.InventoryError(f"Принтер «{args.ref}» не найден")
        status = (
            "USB (вручную)"
            if printer["connection"] == "usb"
            else "Счётчик обновлён вручную"
        )
        db.insert_snapshot(
            conn,
            printer_id=int(printer["id"]),
            online=1,
            snmp_ok=0,
            status=status,
            status_code=None,
            page_count=int(args.count),
            sys_descr="",
            sys_uptime=None,
            supplies_json="[]",
            alerts_json="[]",
        )
        with conn:
            conn.execute(
                "UPDATE installs SET pages_at_install=? "
                "WHERE printer_id=? AND removed_at IS NULL AND pages_at_install IS NULL",
                (int(args.count), int(printer["id"])),
            )
    print(f"{printer['name']}: счётчик страниц = {args.count}")
    return 0


def cmd_mute(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    with db.session(settings) as conn:
        printer = db.get_printer(conn, args.ref)
        if not printer:
            raise inventory.InventoryError(f"Принтер «{args.ref}» не найден")
        if args.hours <= 0:
            db.set_printer_mute(conn, int(printer["id"]), None)
            print(f"Уведомления для {printer['ip']} включены")
        else:
            from datetime import timedelta

            until = db.utc_now() + timedelta(hours=args.hours)
            db.set_printer_mute(
                conn, int(printer["id"]), until.isoformat(timespec="seconds")
            )
            print(f"Уведомления для {printer['ip']} отключены на {args.hours} ч.")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    target = Path(args.path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    source = db.connect(settings)
    try:
        with sqlite3.connect(target) as destination:
            source.backup(destination)
    finally:
        source.close()
    print(f"Резервная копия: {target}")
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    if not settings.telegram_enabled:
        print("Telegram не настроен: задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
        return 1

    async def send() -> None:
        client = TelegramClient(settings.telegram_token)
        try:
            await Notifier(settings, client).send_test()
        finally:
            await client.aclose()

    try:
        asyncio.run(send())
        print("Тестовое сообщение отправлено")
        return 0
    except TelegramError as exc:
        print(f"Ошибка Telegram: {exc}")
        return 1


def cmd_digest(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    if not settings.telegram_enabled:
        print("Telegram не настроен")
        return 1

    async def send() -> None:
        client = TelegramClient(settings.telegram_token)
        try:
            await Notifier(settings, client).send_digest()
        finally:
            await client.aclose()

    asyncio.run(send())
    print("Сводка отправлена")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    server = web.start(settings)
    print(f"Веб-страница: http://{settings.web_host}:{settings.web_port}")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


def cmd_bot(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db.init_db(settings)
    if not settings.telegram_enabled:
        print("Telegram не настроен")
        return 1

    async def run_bot() -> None:
        from .bot import Bot

        client = TelegramClient(settings.telegram_token)
        stop = asyncio.Event()
        try:
            await asyncio.gather(Bot(settings, client).run(stop))
        except (KeyboardInterrupt, asyncio.CancelledError):
            stop.set()
        finally:
            await client.aclose()

    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="printerwatch", description="Мониторинг принтеров по SNMP с Telegram"
    )
    parser.add_argument("--db", help="путь к SQLite (по умолчанию из .env)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="создать БД и импортировать конфиги")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("discover", help="найти принтеры в подсети")
    p.add_argument("--subnet", default="10.1.1.0/24")
    p.add_argument("--concurrency", type=int, default=64)
    p.add_argument(
        "--add", action="store_true", help="добавить найденные принтеры в БД"
    )
    p.add_argument(
        "--yaml", action="store_true", help="вывести YAML для config/printers.yaml"
    )
    p.add_argument("--all", action="store_true", help="показать все SNMP-устройства")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("poll", help="опросить принтеры один раз")
    p.add_argument("--printer", help="IP или имя одного принтера")
    p.set_defaults(func=cmd_poll)

    p = sub.add_parser("status", help="текущий статус")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("printer", help="карточка принтера")
    p.add_argument("ref")
    p.add_argument("--name", help="новое имя принтера")
    p.add_argument("--location", help="новое место")
    p.set_defaults(func=cmd_printer)

    p = sub.add_parser("report", help="отчёт по страницам")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("events", help="события")
    p.add_argument("--open", action="store_true")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("stock", help="склад картриджей")
    stock_sub = p.add_subparsers(dest="action", required=True)
    s = stock_sub.add_parser("list")
    s = stock_sub.add_parser("moves")
    s.add_argument("--limit", type=int, default=20)
    for action, label in (
        ("add", "приход"),
        ("remove", "расход"),
        ("set", "инвентаризация"),
    ):
        s = stock_sub.add_parser(action, help=label)
        s.add_argument("model")
        s.add_argument("qty", type=int)
        s.add_argument("--note", default="")
    s = stock_sub.add_parser("min", help="минимальный остаток")
    s.add_argument("model")
    s.add_argument("qty", type=int)
    p.set_defaults(func=cmd_stock)

    p = sub.add_parser("install", help="установить картридж")
    p.add_argument("ref")
    p.add_argument("model")
    p.add_argument("--no-stock", action="store_true", help="не списывать со склада")
    p.add_argument("--date", help="дата установки, ISO")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("replace", help="заменить картридж")
    p.add_argument("ref")
    p.add_argument("model")
    p.add_argument("--no-stock", action="store_true")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser("pages", help="внести счётчик страниц вручную (USB)")
    p.add_argument("ref")
    p.add_argument("count", type=int)
    p.set_defaults(func=cmd_pages)

    p = sub.add_parser("mute", help="отключить уведомления принтера")
    p.add_argument("ref")
    p.add_argument("--hours", type=int, default=8)
    p.set_defaults(func=cmd_mute)

    p = sub.add_parser("backup", help="резервная копия SQLite")
    p.add_argument("path")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("notify-test", help="тестовое сообщение в Telegram")
    p.set_defaults(func=cmd_notify_test)

    p = sub.add_parser("digest", help="отправить сводку сейчас")
    p.set_defaults(func=cmd_digest)

    p = sub.add_parser("web", help="только веб-страница")
    p.set_defaults(func=cmd_web)

    p = sub.add_parser("bot", help="только Telegram-бот")
    p.set_defaults(func=cmd_bot)

    p = sub.add_parser("run", help="запустить сервис")
    p.set_defaults(func=lambda args: (run_cli(_settings(args)), 0)[1])

    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return int(args.func(args) or 0)
    except (inventory.InventoryError, ValueError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
