import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import text

from jobradar.config import get_settings
from jobradar.db import WORKER_LOCK
from jobradar.logging import configure_logging
from jobradar.models import utcnow
from jobradar.notifications import NotificationService
from jobradar.resources import Resources
from jobradar.scheduling import current_slot, notification_triggers
from jobradar.telegram import Commands, TelegramSender, create_dispatcher, install_commands

log = logging.getLogger(__name__)
SHUTDOWN_TIMEOUT_SECONDS = 40


class WorkerLifecycle:
    """Gate new work and retain running jobs/handlers until shutdown has drained them."""

    def __init__(self) -> None:
        self.accepting = True
        self.active: set[asyncio.Task] = set()

    async def run(self, operation: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        if not self.accepting:
            return None
        task = asyncio.current_task()
        outermost = task not in self.active
        self.active.add(task)
        try:
            return await operation(*args)
        finally:
            if outermost:
                self.active.discard(task)

    def job(self, operation: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(operation)
        async def tracked(*args: Any) -> Any:
            return await self.run(operation, *args)

        return tracked

    async def middleware(self, handler: Callable, event: Any, data: dict) -> Any:
        return await self.run(handler, event, data)


async def shutdown_worker(
    lifecycle: WorkerLifecycle,
    scheduler: AsyncIOScheduler,
    dispatcher: Any,
    polling: asyncio.Task | None,
    heartbeat: asyncio.Task | None,
    *,
    fail_closed: bool = False,
) -> None:
    """Stop intake, then drain inside the singleton connection's context.

    Keep the heartbeat alive during a normal drain. If it loses the lock connection,
    cancel immediately rather than continuing sends without singleton ownership.
    """
    lifecycle.accepting = False
    if scheduler.running:
        scheduler.pause()

    async def stop_polling() -> None:
        if polling and not polling.done():
            try:
                await dispatcher.stop_polling()
            except RuntimeError:
                # Polling can fail before aiogram has finished initializing its stop events.
                polling.cancel()
            await asyncio.gather(polling, return_exceptions=True)

    async def drain_jobs() -> None:
        if lifecycle.active:
            await asyncio.gather(*tuple(lifecycle.active), return_exceptions=True)

    # A suspended scheduler may already have queued callbacks. The closed gate keeps
    # those callbacks from beginning application work when they next run.
    draining = {asyncio.create_task(stop_polling()), asyncio.create_task(drain_jobs())}
    deadline = asyncio.get_running_loop().time() + SHUTDOWN_TIMEOUT_SECONDS
    try:
        while draining and not fail_closed:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            watched = draining | ({heartbeat} if heartbeat else set())
            done, _ = await asyncio.wait(
                watched,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
            if heartbeat in done:
                fail_closed = True
                break
            await asyncio.gather(*done, return_exceptions=True)
            draining.difference_update(done)
    finally:
        # Await cancellation before closing clients, even when the drain deadline or
        # lock connection fails. asyncio-aware HTTP/DB calls release their resources.
        pending = set(lifecycle.active) | draining
        if polling and not polling.done():
            pending.add(polling)
        if heartbeat and not heartbeat.done():
            pending.add(heartbeat)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if scheduler.running:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)


async def run() -> None:
    settings = get_settings()
    settings.require_telegram()
    configure_logging(settings.log_level)
    resources = Resources(settings)
    bot = Bot(settings.bot_token.get_secret_value())
    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    stop = asyncio.Event()
    tasks: list[asyncio.Task] = []
    lifecycle = WorkerLifecycle()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows local development.
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        async with resources.db.engine.connect() as guard:
            if not await guard.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK}
            ):
                raise RuntimeError("Another JobRadar worker is already running")
            await guard.commit()
            sender = TelegramSender(
                bot, settings.admin_telegram_id, resources.repo, settings.timezone
            )
            notifications = NotificationService(
                resources.repo,
                resources.collector,
                resources.provider,
                resources.matcher,
                sender,
            )

            @lifecycle.job
            async def safe_collect() -> None:
                try:
                    await resources.collector.run()
                except Exception as exc:
                    log.error("scheduled_collection_failed error_type=%s", type(exc).__name__)

            @lifecycle.job
            async def safe_dispatch() -> None:
                try:
                    await notifications.dispatch()
                except Exception as exc:
                    log.error("outbox_dispatch_failed error_type=%s", type(exc).__name__)

            @lifecycle.job
            async def delivery_window(hour: int, minute: int) -> None:
                try:
                    slot_id, slot_time = current_slot(settings, hour, minute)
                    await notifications.enqueue(slot_id, slot_time)
                    await safe_dispatch()
                except Exception as exc:
                    log.error("delivery_window_failed error_type=%s", type(exc).__name__)

            async def heartbeat() -> None:
                while True:
                    # If the connection holding the singleton lock dies, exit. Never reconnect
                    # transparently and continue polling without owning the lock.
                    await guard.execute(text("SELECT 1"))
                    await guard.commit()
                    await resources.repo.set_setting("worker_heartbeat", utcnow().isoformat())
                    await asyncio.sleep(30)

            scheduler.add_job(
                safe_collect,
                "interval",
                minutes=settings.collection_interval_minutes,
                id="collection",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
            scheduler.add_job(
                safe_dispatch,
                "interval",
                seconds=30,
                id="outbox",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=30,
            )
            for i, trigger in enumerate(notification_triggers(settings)):
                configured_time = settings.notification_times.split(",")[i]
                scheduler.add_job(
                    delivery_window,
                    trigger,
                    id=f"window-{i}",
                    args=[int(configured_time[:2]), int(configured_time[3:])],
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=60,
                )

            async def ingest_channel(message) -> None:
                await resources.provider.ingest_channel_post(message, resources.matcher)

            dispatcher = create_dispatcher(
                settings,
                Commands(resources.repo, sender, resources.provider),
                ingest_channel,
            )
            dispatcher.update.outer_middleware(lifecycle.middleware)
            # A new bot may not have a chat with the user yet; /start establishes it.
            try:
                await install_commands(bot, settings.admin_telegram_id)
            except Exception as exc:
                log.warning("command_menu_unavailable error_type=%s", type(exc).__name__)
            heartbeat_task = polling_task = None
            try:
                scheduler.start()
                heartbeat_task = asyncio.create_task(heartbeat())
                polling_task = asyncio.create_task(
                    dispatcher.start_polling(
                        bot,
                        handle_signals=False,
                        close_bot_session=False,
                        allowed_updates=[
                            "message",
                            "callback_query",
                            "channel_post",
                            "edited_channel_post",
                        ],
                        tasks_shutdown_timeout=SHUTDOWN_TIMEOUT_SECONDS,
                    )
                )
                tasks = [heartbeat_task, polling_task, asyncio.create_task(stop.wait())]
                # Startup collection only. Never synthesize missed notification slots.
                tasks.append(asyncio.create_task(safe_collect()))
                done, _ = await asyncio.wait(tasks[:3], return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if not task.cancelled() and task.exception():
                        raise task.exception()
            finally:
                # Remain inside guard's context until application work has stopped.
                await shutdown_worker(
                    lifecycle,
                    scheduler,
                    dispatcher,
                    polling_task,
                    heartbeat_task,
                    fail_closed=bool(heartbeat_task and heartbeat_task.done()),
                )
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await bot.session.close()
        await resources.close()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Third-party exception text can contain credential-bearing URLs.
        log.error("worker_stopped error_type=%s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
