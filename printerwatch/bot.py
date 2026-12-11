"""Telegram-бот: команды управления и статус."""

from __future__ import annotations

import asyncio
import html
import logging
import shlex
from datetime import timedelta
from typing import Any

from . import db, inventory, poll, report
from .config import Settings
from .notify import TelegramClient, TelegramError

log = logging.getLogger(__name__)

HELP = """printerwatch — мониторинг принтеров

/status — сводка и статус принтеров
/printers — список принтеров
/printer <ip|имя> — карточка принтера
/supplies — низкие расходники
/stock — склад картриджей
/stock add <модель> <кол-во> — приход
/stock set <модель> <кол-во> — инвентаризация
/stock min <модель> <кол-во> — минимальный остаток
/install <ip> <модель> [--no-stock] — установить картридж
/replace <ip> <модель> [--no-stock] — заменить картридж
/pages <ip|имя> <страниц> — внести счётчик вручную
/report [дней] — отчёт по страницам
/events [open] — события
/poll — опросить принтеры сейчас
/mute <ip> [часов] — отключить уведомления
/unmute <ip> — включить уведомления
/thread — присылать уведомления в эту тему (написать в нужной теме)
/digest — отправить сводку
/id — показать chat_id
/help — эта справка

Модели с пробелами берите в кавычки: /stock add "HP CE505A" 2
"""


def _mono_chunks(text: str, limit: int = 3800) -> list[str]:
    """Разбить текст на куски для <pre>, не разрывая строки."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            if current:
                chunks.append(current)
            current = ""
        current += line
    if current.strip():
        chunks.append(current)
    return chunks or [text]


class Bot:
    def __init__(self, settings: Settings, client: TelegramClient):
        self.settings = settings
        self.client = client

    async def run(self, stop: asyncio.Event) -> None:
        await self.client.delete_webhook()
        with db.session(self.settings) as conn:
            offset = int(db.get_setting(conn, "telegram_offset", "0") or 0)
        log.info("Telegram-бот запущен")
        while not stop.is_set():
            try:
                updates = await self.client.get_updates(offset, timeout=25)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — сеть/Telegram могут упасть любым образом
                log.warning("getUpdates: %s", exc)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except TimeoutError:
                    pass
                continue
            for update in updates:
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                try:
                    await self.handle_update(update)
                except Exception:
                    log.exception("Ошибка обработки update")
            if updates:
                with db.session(self.settings) as conn:
                    db.set_setting(conn, "telegram_offset", str(offset))

    async def handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        thread_id = message.get("message_thread_id")
        if chat_id is None:
            return
        if not text:
            # Служебное сообщение (например, бота добавили в группу).
            newcomers = message.get("new_chat_members") or []
            log.info(
                "Служебное сообщение: chat_id=%s (%s), new_chat_members=%s",
                chat_id,
                chat.get("title") or chat.get("type"),
                [u.get("username") for u in newcomers],
            )
            if newcomers:
                try:
                    await self.client.send_message(
                        f"Привет! Я слежу за принтерами. Этот chat_id: {chat_id}\n"
                        "Пропишите его в TELEGRAM_CHAT_ID (или TELEGRAM_ADMIN_IDS) "
                        "и перезапустите сервис.",
                        chat_id,
                        parse_mode=None,
                    )
                except TelegramError as exc:
                    log.warning("Не удалось ответить в новом чате: %s", exc)
            return
        command, _, rest = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        if not command.startswith("/"):
            return

        configured = bool(
            self.settings.telegram_chat_id or self.settings.telegram_admin_ids
        )
        authorized = self.settings.is_authorized(chat_id)
        if not configured:
            log.info(
                "Бот не настроен: chat_id=%s (%s), тема=%s, команда: %s",
                chat_id,
                chat.get("title") or chat.get("type"),
                thread_id,
                text[:64],
            )
            await self.reply(
                chat_id,
                f"Ваш chat_id: {chat_id}\n"
                "Пропишите его в TELEGRAM_CHAT_ID (или TELEGRAM_ADMIN_IDS) и перезапустите сервис.",
                thread_id=thread_id,
            )
            return
        if not authorized:
            await self.reply(
                chat_id,
                f"Доступ запрещён. Ваш chat_id: {chat_id}",
                thread_id=thread_id,
            )
            return
        if command == "/digest":
            from .notify import digest_text, strip_html

            try:
                await self.client.send_message(
                    strip_html(digest_text(self.settings)),
                    chat_id,
                    parse_mode=None,
                    thread_id=thread_id,
                )
            except TelegramError as exc:
                await self.reply(chat_id, f"Ошибка: {exc}", thread_id=thread_id)
            return

        try:
            answer, monospace = await self.execute(
                command, rest.strip(), chat_id, thread_id
            )
        except (inventory.InventoryError, ValueError) as exc:
            answer, monospace = f"Ошибка: {exc}", False
        except Exception:
            log.exception("Команда %s", command)
            answer, monospace = "Внутренняя ошибка, смотрите лог сервиса.", False
        if answer:
            await self.reply(chat_id, answer, monospace=monospace, thread_id=thread_id)

    async def reply(
        self,
        chat_id: int,
        text: str,
        monospace: bool = False,
        thread_id: int | None = None,
    ) -> None:
        """Ответить. monospace=True — таблица в <pre>, чтобы колонки ровно стояли."""
        try:
            if not monospace:
                await self.client.send_message(
                    text, chat_id, parse_mode=None, thread_id=thread_id
                )
                return
            for chunk in _mono_chunks(text):
                await self.client.send_message(
                    f"<pre>{html.escape(chunk)}</pre>",
                    chat_id,
                    parse_mode="HTML",
                    thread_id=thread_id,
                )
        except TelegramError as exc:
            log.warning("sendMessage: %s", exc)

    async def execute(
        self, command: str, rest: str, chat_id: int, thread_id: int | None = None
    ) -> tuple[str, bool]:
        """Возвращает (текст, выводить_моноширинным)."""
        if command in ("/start", "/help"):
            return HELP + f"\nВаш chat_id: {chat_id}", False

        if command == "/thread":
            # Запомнить тему, в которую пишутся уведомления.
            with db.session(self.settings) as conn:
                if thread_id and thread_id != 1:
                    db.set_setting(conn, "telegram_thread_id", str(thread_id))
                    return (
                        f"Принято: уведомления будут приходить в эту тему (id {thread_id}).",
                        False,
                    )
                db.set_setting(conn, "telegram_thread_id", "")
                return "Принято: уведомления будут приходить в «Общий».", False

        if command in ("/status", "/printers"):
            return report.status_text(self.settings), True

        if command == "/printer":
            if not rest:
                return "Укажите IP или имя: /printer 10.1.1.67", False
            return report.printer_detail(self.settings, rest), True

        if command == "/supplies":
            return report.low_supplies_text(self.settings, limit=50), True

        if command == "/stock":
            return self.stock_command(rest)

        if command in ("/install", "/replace"):
            return await self.inventory_command(command, rest)

        if command == "/pages":
            args = _split(rest)
            if len(args) < 2 or not args[1].isdigit():
                return "Формат: /pages <ip|имя> <страниц>", False
            with db.session(self.settings) as conn:
                printer = db.get_printer(conn, args[0])
                if not printer:
                    return f"Принтер «{args[0]}» не найден", False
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
                    page_count=int(args[1]),
                    sys_descr="",
                    sys_uptime=None,
                    supplies_json="[]",
                    alerts_json="[]",
                )
                with conn:
                    conn.execute(
                        "UPDATE installs SET pages_at_install=? "
                        "WHERE printer_id=? AND removed_at IS NULL "
                        "AND pages_at_install IS NULL",
                        (int(args[1]), int(printer["id"])),
                    )
            return f"{printer['name']}: счётчик страниц = {args[1]}", False

        if command == "/report":
            days = 7
            if rest.strip().isdigit():
                days = max(1, min(365, int(rest.strip())))
            return report.report_text(self.settings, days), True

        if command == "/events":
            return (
                report.events_text(
                    self.settings,
                    only_open=rest.strip().lower() in ("open", "открытые"),
                ),
                True,
            )

        if command == "/poll":
            await poll.poll_all(self.settings)
            return report.status_text(self.settings), True

        if command == "/mute":
            return self.mute_command(rest, mute=True)

        if command == "/unmute":
            return self.mute_command(rest, mute=False)

        if command == "/id":
            return f"Ваш chat_id: {chat_id}", False

        return "Неизвестная команда. /help — список.", False

    def stock_command(self, rest: str) -> tuple[str, bool]:
        args = _split(rest)
        if not args or args[0] in ("list", "список"):
            return report.stock_text(self.settings), True
        action = args[0].lower()
        if action in ("add", "приход", "remove", "расход", "set", "установить", "min"):
            if len(args) < 3:
                return "Формат: /stock add <модель> <кол-во>", False
            model = args[1]
            qty = int(args[2])
            with db.session(self.settings) as conn:
                if action in ("add", "приход"):
                    inventory.add_stock(
                        conn, model, abs(qty), reason="purchase", note="telegram"
                    )
                elif action in ("remove", "расход"):
                    inventory.add_stock(
                        conn, model, -abs(qty), reason="writeoff", note="telegram"
                    )
                elif action == "min":
                    cart = inventory.find_cartridge(conn, model)
                    if not cart:
                        raise inventory.InventoryError(f"Картридж {model} не найден")
                    with conn:
                        conn.execute(
                            "UPDATE cartridges SET min_stock=?, updated_at=? WHERE id=?",
                            (qty, db.utc_now_iso(), cart["id"]),
                        )
                else:
                    inventory.set_stock(conn, model, qty, note="telegram")
                row = inventory.find_cartridge(conn, model)
            return (
                (
                    f"{row['model']}: остаток {row['stock_qty']} шт., "
                    f"минимум {row['min_stock']}"
                ),
                False,
            )
        return "Неизвестное действие. /stock list | add | remove | set | min", False

    async def inventory_command(self, command: str, rest: str) -> tuple[str, bool]:
        args = [arg for arg in _split(rest) if arg != "--no-stock"]
        consume = "--no-stock" not in rest
        if len(args) < 2:
            return f"Формат: {command} <ip|имя> <модель> [--no-stock]", False
        ref, model = args[0], args[1]
        with db.session(self.settings) as conn:
            printer = db.get_printer(conn, ref)
            if not printer:
                return f"Принтер «{ref}» не найден", False
            if command == "/install":
                row = inventory.install(
                    conn, printer, model, consume_stock=consume, notes="telegram"
                )
                return (
                    (
                        f"Установлен {row['model']} на {printer['ip']}.\n"
                        f"Счётчик на момент установки: "
                        f"{row['pages_at_install'] if row['pages_at_install'] is not None else '—'}"
                    ),
                    False,
                )
            old, new = inventory.replace(
                conn, printer, model, consume_stock=consume, notes="telegram"
            )
            used = None
            if (
                old["pages_at_remove"] is not None
                and old["pages_at_install"] is not None
            ):
                used = int(old["pages_at_remove"]) - int(old["pages_at_install"])
            return (
                (
                    f"Заменён {old['model']} → {new['model']} на {printer['ip']}.\n"
                    f"На отслужившем: {used if used is not None else '—'} стр."
                ),
                False,
            )

    def mute_command(self, rest: str, *, mute: bool) -> tuple[str, bool]:
        args = _split(rest)
        if not args:
            return "Формат: /mute <ip|имя> [часов]", False
        with db.session(self.settings) as conn:
            printer = db.get_printer(conn, args[0])
            if not printer:
                return f"Принтер «{args[0]}» не найден", False
            if not mute:
                db.set_printer_mute(conn, int(printer["id"]), None)
                return f"Уведомления для {printer['ip']} включены", False
            hours = 8
            if len(args) > 1 and args[1].isdigit():
                hours = max(1, min(24 * 30, int(args[1])))
            until = db.utc_now() + timedelta(hours=hours)
            db.set_printer_mute(
                conn, int(printer["id"]), until.isoformat(timespec="seconds")
            )
            return f"Уведомления для {printer['ip']} отключены на {hours} ч.", False


def _split(text: str) -> list[str]:
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return text.split()
