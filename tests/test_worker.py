import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from jobradar import worker


@pytest.mark.integration
async def test_worker_startup_and_shutdown_without_telegram(rig, monkeypatch):
    rig.settings.bot_token = SecretStr("123456:test-only-token")
    rig.close = AsyncMock()
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))

    async def polling(*args, **kwargs):
        for _ in range(50):
            if await rig.repo.setting("worker_heartbeat"):
                break
            await asyncio.sleep(0.01)
        assert await rig.repo.setting("worker_heartbeat")

    dispatcher = SimpleNamespace(
        start_polling=AsyncMock(side_effect=polling),
        stop_polling=AsyncMock(),
        update=SimpleNamespace(outer_middleware=Mock()),
    )
    monkeypatch.setattr(worker, "get_settings", lambda: rig.settings)
    monkeypatch.setattr(worker, "Resources", lambda _: rig)
    monkeypatch.setattr(worker, "Bot", lambda _: bot)
    monkeypatch.setattr(worker, "create_dispatcher", lambda *_: dispatcher)
    monkeypatch.setattr(worker, "install_commands", AsyncMock())
    await worker.run()
    dispatcher.start_polling.assert_awaited_once()
    rig.close.assert_awaited_once()
    bot.session.close.assert_awaited_once()


async def test_shutdown_drains_delivery_before_unlock_or_resource_close(settings, monkeypatch):
    settings.bot_token = SecretStr("123456:test-only-token")
    entered, release, paused, polling_stopped = (asyncio.Event() for _ in range(4))
    state = {"lock_held": False, "delivered": False}
    jobs, running_jobs = {}, []
    guard = SimpleNamespace(
        scalar=AsyncMock(return_value=True), execute=AsyncMock(), commit=AsyncMock()
    )

    @asynccontextmanager
    async def connection():
        state["lock_held"] = True
        try:
            yield guard
        finally:
            assert state["delivered"]
            state["lock_held"] = False

    async def dispatch():
        entered.set()
        await release.wait()
        assert state["lock_held"]
        state["delivered"] = True

    class Scheduler:
        running = False

        def add_job(self, function, *args, id, **kwargs):
            jobs[id] = function

        def start(self):
            self.running = True
            running_jobs.append(asyncio.create_task(jobs["outbox"]()))

        def pause(self):
            paused.set()

        def shutdown(self, **kwargs):
            assert state["delivered"]
            self.running = False

    async def polling(*args, **kwargs):
        assert kwargs["tasks_shutdown_timeout"] == worker.SHUTDOWN_TIMEOUT_SECONDS
        await polling_stopped.wait()

    async def stop_polling():
        polling_stopped.set()

    async def close_resources():
        assert state["delivered"] and not state["lock_held"]

    callbacks = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: callbacks.setdefault(sig, cb))
    resources = SimpleNamespace(
        db=SimpleNamespace(engine=SimpleNamespace(connect=connection)),
        repo=SimpleNamespace(set_setting=AsyncMock()),
        collector=SimpleNamespace(run=AsyncMock()),
        provider=object(),
        matcher=object(),
        close=AsyncMock(side_effect=close_resources),
    )
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    dispatcher = SimpleNamespace(
        start_polling=AsyncMock(side_effect=polling),
        stop_polling=AsyncMock(side_effect=stop_polling),
        update=SimpleNamespace(outer_middleware=Mock()),
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "Resources", lambda _: resources)
    monkeypatch.setattr(worker, "Bot", lambda _: bot)
    monkeypatch.setattr(worker, "AsyncIOScheduler", lambda **kwargs: Scheduler())
    monkeypatch.setattr(
        worker,
        "NotificationService",
        lambda *_: SimpleNamespace(
            dispatch=dispatch,
            enqueue=AsyncMock(),
        ),
    )
    monkeypatch.setattr(worker, "create_dispatcher", lambda *_: dispatcher)
    monkeypatch.setattr(worker, "install_commands", AsyncMock())
    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(entered.wait(), 1)
    callbacks[worker.signal.SIGTERM]()
    await asyncio.wait_for(paused.wait(), 1)
    await asyncio.wait_for(polling_stopped.wait(), 1)
    assert not task.done() and state["lock_held"]
    bot.session.close.assert_not_awaited()
    release.set()
    await asyncio.wait_for(task, 1)
    await asyncio.gather(*running_jobs)
    resources.close.assert_awaited_once()
    dispatcher.stop_polling.assert_awaited_once()


async def test_closed_gate_blocks_queued_jobs_and_new_handlers():
    lifecycle = worker.WorkerLifecycle()
    operation = AsyncMock()
    lifecycle.accepting = False
    await lifecycle.job(operation)()
    await lifecycle.middleware(operation, object(), {})
    operation.assert_not_awaited()


@pytest.mark.parametrize("lock_lost", [False, True])
async def test_shutdown_cancels_and_awaits_work_after_deadline_or_lock_loss(monkeypatch, lock_lost):
    lifecycle = worker.WorkerLifecycle()
    entered, cleaned = asyncio.Event(), asyncio.Event()

    @lifecycle.job
    async def blocked_job():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    job = asyncio.create_task(blocked_job())
    await entered.wait()
    scheduler = SimpleNamespace(running=True, pause=Mock(), shutdown=Mock())
    monkeypatch.setattr(worker, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    heartbeat = None
    if lock_lost:

        async def disconnected():
            raise ConnectionError("lost singleton connection")

        heartbeat = asyncio.create_task(disconnected())
    await asyncio.wait_for(
        worker.shutdown_worker(
            lifecycle,
            scheduler,
            SimpleNamespace(),
            None,
            heartbeat,
        ),
        1,
    )
    assert job.cancelled() and cleaned.is_set()
    scheduler.shutdown.assert_called_once_with(wait=False)
    if heartbeat:
        with pytest.raises(ConnectionError):
            await heartbeat
