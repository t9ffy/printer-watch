"""Запуск сервиса: опрос, уведомления, бот, web, планировщик."""

from __future__ import annotations

import asyncio
import logging
import signal

from . import db, inventory, poll, web
from . import zabbix as zabbix_push
from .bot import Bot
from .config import Settings
from .notify import Notifier, TelegramClient
from .snmp import SnmpClient

log = logging.getLogger(__name__)


async def _poll_loop(
    settings: Settings, client: SnmpClient, stop: asyncio.Event
) -> None:
    while not stop.is_set():
        snapshots = await poll.poll_all(settings, client=client)
        online = sum(1 for snap in snapshots if snap.online and snap.snmp_ok)
        log.info("Опрос: %s/%s онлайн", online, len(snapshots))
        await zabbix_push.push_snapshots(settings, snapshots)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.poll_interval)
        except TimeoutError:
            pass


async def _scheduler_loop(
    settings: Settings, notifier: Notifier | None, stop: asyncio.Event
) -> None:
    while not stop.is_set():
        now = settings.local_now()
        today = now.date().isoformat()
        with db.session(settings) as conn:
            last_digest = db.get_setting(conn, "last_digest_date")
            last_prune = db.get_setting(conn, "last_prune_date")
        if (
            now.time() >= settings.digest_at()
            and last_digest != today
            and settings.digest_enabled
            and notifier is not None
            and settings.telegram_enabled
        ):
            try:
                await notifier.send_digest()
                log.info("Ежедневная сводка отправлена")
                with db.session(settings) as conn:
                    db.set_setting(conn, "last_digest_date", today)
            except Exception:
                log.exception("Не удалось отправить сводку")
        if last_prune != today:
            with db.session(settings) as conn:
                snaps, events = db.prune_history(conn, settings.retention_days)
                db.set_setting(conn, "last_prune_date", today)
            if snaps or events:
                log.info("Очистка истории: %s снимков, %s событий", snaps, events)
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except TimeoutError:
            pass


async def run(settings: Settings) -> None:
    db.init_db(settings)
    with db.session(settings) as conn:
        inventory.load_catalog(conn, settings.cartridges_config)
        printers_count = len(db.list_printers(conn))
    log.info("Принтеров в базе: %s, БД: %s", printers_count, settings.db_path)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    client = SnmpClient(settings)
    notifier: Notifier | None = None
    tg: TelegramClient | None = None
    if settings.telegram_token:
        tg = TelegramClient(settings.telegram_token)
        if settings.telegram_chat_id:
            notifier = Notifier(settings, tg)
        else:
            log.warning(
                "TELEGRAM_CHAT_ID не задан: бот работает только для выдачи chat_id "
                "(напишите боту /start)"
            )
    else:
        log.warning("Telegram не настроен: уведомления и бот отключены")

    tasks: list[asyncio.Task] = [
        asyncio.create_task(_poll_loop(settings, client, stop), name="poll"),
        asyncio.create_task(
            _scheduler_loop(settings, notifier, stop), name="scheduler"
        ),
    ]
    if notifier and tg:
        tasks.append(asyncio.create_task(notifier.run(stop), name="notifier"))
    if tg:
        tasks.append(asyncio.create_task(Bot(settings, tg).run(stop), name="bot"))

    server = None
    if settings.web_enabled:
        server = web.start(settings)

    try:
        await stop.wait()
    except KeyboardInterrupt:
        stop.set()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if server is not None:
            server.shutdown()
            server.server_close()
        if tg is not None:
            await tg.aclose()
        log.info("Остановлено")


def run_cli(settings: Settings) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # basicConfig не перенастраивает уже созданный логгер (CLI ставит WARNING),
    # поэтому уровень задаём явно.
    logging.getLogger().setLevel(logging.INFO)
    # httpx на INFO пишет URL Telegram API вместе с токеном — не нужно в журнале.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        pass
