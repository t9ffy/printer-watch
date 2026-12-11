"""Telegram API, отправка событий и ежедневная сводка."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import timedelta
from typing import Any

import httpx

from . import db, report
from .config import Settings

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    pass


class TelegramClient:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org"):
        self.token = token
        self.api_base = api_base.rstrip("/")
        self._client = httpx.AsyncClient(timeout=35.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, **params: Any) -> Any:
        if not self.token:
            raise TelegramError("TELEGRAM_BOT_TOKEN не задан")
        url = f"{self.api_base}/bot{self.token}/{method}"
        try:
            response = await self._client.post(url, json=params)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            detail = str(exc).replace(self.token, "***")
            raise TelegramError(f"Telegram HTTP error: {detail}") from exc
        if not data.get("ok"):
            raise TelegramError(str(data.get("description") or data))
        return data.get("result")

    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe") or {}

    async def delete_webhook(self) -> None:
        try:
            await self.call("deleteWebhook", drop_pending_updates=False)
        except TelegramError as exc:
            log.warning("deleteWebhook: %s", exc)

    async def get_updates(
        self, offset: int | None = None, timeout: int = 25
    ) -> list[dict]:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            params["offset"] = offset
        result = await self.call("getUpdates", **params)
        return result or []

    async def send_message(
        self,
        text: str,
        chat_id: str | int | None = None,
        *,
        parse_mode: str = "HTML",
        reply_to: int | None = None,
        thread_id: int | None = None,
    ) -> None:
        target = chat_id if chat_id is not None else None
        if target is None:
            raise TelegramError("Не задан chat_id")
        for chunk in _split_text(text, 4000):
            params: dict[str, Any] = {
                "chat_id": target,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                params["parse_mode"] = parse_mode
            if reply_to:
                params["reply_to_message_id"] = reply_to
                reply_to = None
            if thread_id:
                params["message_thread_id"] = thread_id
            await self.call("sendMessage", **params)


def _split_text(text: str, limit: int) -> list[str]:
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit:
            if current:
                chunks.append(current.rstrip())
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current.rstrip())
    return chunks


def format_event(event: Any, settings: Settings) -> str:
    icon = {"critical": "🔴", "warning": "🟠", "info": "🔵"}.get(
        event["severity"], "⚪"
    )
    ts = report.fmt_ts(settings, event["ts"])
    ip = event["printer_ip"] or ""
    footer = f"{ts}" + (f" · {html.escape(ip)}" if ip else "")
    return f"{icon} {html.escape(event['message'])}\n<i>{footer}</i>"


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def digest_text(settings: Settings) -> str:
    counts = report.summary(settings)
    now = settings.local_now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    with db.session(settings) as conn:
        deltas = report.page_deltas(conn, yesterday, today)
        low = conn.execute(
            "SELECT s.*, p.name AS printer_name, p.ip AS printer_ip FROM supplies_current s "
            "JOIN printers p ON p.id=s.printer_id "
            "WHERE s.percent IS NOT NULL AND s.percent <= ? "
            "AND s.kind IN ('toner','ink','drum','developer') "
            "ORDER BY s.percent LIMIT 8",
            (settings.low_warn,),
        ).fetchall()
        open_events = db.list_events(conn, limit=5, only_open=True)
    pages = sum(int(item.get("pages") or 0) for item in deltas.values())
    lines = [
        f"🖨 <b>Принтеры за {now.strftime('%d.%m.%Y')}</b>",
        "",
        f"Онлайн: <b>{counts['online']}/{counts['network_total']}</b> сетевых",
        f"USB (вручную): <b>{counts['usb_total']}</b>",
        f"Напечатано вчера: <b>{pages}</b> стр.",
        f"Низких расходников: <b>{counts['low_supplies']}</b>",
        f"Открытых событий: <b>{counts['open_events']}</b>",
    ]
    if low:
        lines.append("")
        lines.append("<b>Расходники:</b>")
        for row in low:
            mark = "❗" if row["percent"] <= settings.low_crit else "⚠"
            lines.append(
                f"{mark} {html.escape(row['printer_name'])} ({row['printer_ip']}): "
                f"{html.escape(report.supply_label(row))} — {row['percent']:.0f}%"
            )
    if open_events:
        lines.append("")
        lines.append("<b>Открытые события:</b>")
        for event in open_events:
            lines.append(f"• {html.escape(event['message'])}")
    stock_low = report.stock_low_text(settings)
    if stock_low:
        lines.append("")
        lines.append("<b>Склад:</b>")
        lines.append(html.escape(stock_low))
    return "\n".join(lines)


class Notifier:
    def __init__(self, settings: Settings, client: TelegramClient):
        self.settings = settings
        self.client = client

    async def run(self, stop: asyncio.Event) -> None:
        with db.session(self.settings) as conn:
            skipped = db.skip_old_unsent_events(conn, 24)
            if skipped:
                log.info("Пропущено старых неотправленных событий: %s", skipped)
        while not stop.is_set():
            try:
                sent = await self.dispatch_once()
            except Exception:
                log.exception("Ошибка диспетчера уведомлений")
                sent = 0
            try:
                await asyncio.wait_for(stop.wait(), timeout=5 if sent else 15)
            except TimeoutError:
                pass

    def _thread_id(self) -> int | None:
        """Тема форума для уведомлений (команда /thread), пусто = «Общий»."""
        with db.session(self.settings) as conn:
            value = db.get_setting(conn, "telegram_thread_id", "")
        return int(value) if value.isdigit() else None

    async def dispatch_once(self) -> int:
        with db.session(self.settings) as conn:
            events = db.unsent_events(conn, limit=15)
        thread_id = self._thread_id()
        sent = 0
        for event in events:
            if db.is_muted(event):
                with db.session(self.settings) as conn:
                    db.mark_event_sent(conn, int(event["id"]))
                continue
            try:
                await self.client.send_message(
                    format_event(event, self.settings),
                    self.settings.telegram_chat_id,
                    thread_id=thread_id,
                )
                with db.session(self.settings) as conn:
                    db.mark_event_sent(conn, int(event["id"]))
                sent += 1
                await asyncio.sleep(0.3)
            except Exception as exc:  # noqa: BLE001 — сеть/Telegram могут упасть любым образом
                log.warning("Не удалось отправить событие #%s: %s", event["id"], exc)
                with db.session(self.settings) as conn:
                    db.mark_event_sent(conn, int(event["id"]), str(exc))
                break
        return sent

    async def send_digest(self) -> None:
        text = digest_text(self.settings)
        if len(text) > 3500:
            text = strip_html(text)
            parse_mode = None
        else:
            parse_mode = "HTML"
        await self.client.send_message(
            text,
            self.settings.telegram_chat_id,
            parse_mode=parse_mode,
            thread_id=self._thread_id(),
        )

    async def send_test(self) -> None:
        text = (
            "✅ <b>printerwatch</b> на связи.\n"
            f"Принтеров в базе: {report.summary(self.settings)['total']}.\n"
            "Уведомления настроены."
        )
        await self.client.send_message(
            text, self.settings.telegram_chat_id, thread_id=self._thread_id()
        )
