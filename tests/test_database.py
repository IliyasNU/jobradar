import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text

from jobradar.db import WORKER_LOCK
from jobradar.models import Notification, Vacancy, VacancyView, utcnow
from jobradar.notifications import DeliveryError, NotificationService
from jobradar.providers.hh import ProviderError
from jobradar.repository import Repository

pytestmark = pytest.mark.integration


async def test_upsert_preserves_identity_and_collection_time(rig, vacancy):
    await rig.collector.run()
    first = await rig.repo.random()
    await rig.repo.upsert(
        vacancy.model_copy(update={"company": "Updated Company"}), rig.matcher.evaluate(vacancy)
    )
    second = await rig.repo.random()
    assert second.id == first.id and second.company == "Updated Company"
    assert second.collected_at == first.collected_at
    async with rig.db.sessions() as session:
        assert await session.scalar(select(func.count(Vacancy.id))) == 1


async def test_concurrent_collection_is_serialized(rig):
    original = rig.provider.collect
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow():
        entered.set()
        await release.wait()
        async for row in original():
            yield row

    rig.provider.collect = slow
    first = asyncio.create_task(rig.collector.run())
    await entered.wait()
    try:
        assert (await rig.collector.run())["status"] == "already_running"
    finally:
        release.set()
        await first


async def test_provider_failure_not_recorded_as_success(rig):
    async def failed():
        raise ProviderError("unavailable")
        yield  # Make the failure an async generator.

    rig.provider.collect = failed
    with pytest.raises(ProviderError):
        await rig.collector.run()
    assert await rig.repo.setting("last_successful_collection") is None
    assert (await rig.repo.setting("last_collection_result"))["status"] == "failed"
    history = await rig.repo.collection_history()
    assert history[0]["status"] == "failed" and history[0]["error_type"] == "ProviderError"


async def test_interrupted_collection_preserved_in_history(rig):
    await rig.repo.start_collection(["interrupted query"])
    await rig.collector.run()
    history = await rig.repo.collection_history()
    assert [r["status"] for r in history] == ["ok", "interrupted"]


async def test_view_uniqueness_and_unseen_preference(rig, vacancy):
    await rig.collector.run()
    first = await rig.repo.random()
    await rig.repo.view(first.id, "manual")
    await rig.repo.view(first.id, "manual")
    second = vacancy.model_copy(update={"external_id": "1002"})
    await rig.repo.upsert(second, rig.matcher.evaluate(second))
    assert (await rig.repo.random()).external_id == "1002"
    async with rig.db.sessions() as session:
        assert await session.scalar(select(func.count(VacancyView.id))) == 1


async def test_scheduled_selection_dedup_and_restart(rig):
    await rig.collector.run()
    now = utcnow()
    assert await rig.notifications.enqueue("slot-1", now) == 1
    assert await rig.notifications.enqueue("slot-1", now) == 0
    restarted = NotificationService(rig.repo, rig.collector, rig.provider, rig.matcher, rig.sender)
    assert await restarted.dispatch() == 1
    assert await restarted.dispatch() == 0
    assert await restarted.enqueue("slot-2", now) == 0
    assert (await rig.repo.stats())["notifications_delivered"] == 1
    rig.sender.send.assert_awaited_once()


async def test_concurrent_slots_and_dispatchers(rig):
    await rig.collector.run()
    counts = await asyncio.gather(
        rig.notifications.enqueue("slot-1", utcnow()),
        rig.notifications.enqueue("slot-2", utcnow()),
    )
    assert sum(counts) == 1
    assert (
        sum(await asyncio.gather(rig.notifications.dispatch(), rig.notifications.dispatch())) == 1
    )
    assert rig.sender.send.await_count == 1


async def test_pause_persistence_and_collection_continues(rig):
    await rig.repo.set_setting("notifications_paused", True)
    assert (await rig.collector.run())["stored"] == 1
    restarted_repo = Repository(rig.db, rig.settings)
    assert await restarted_repo.paused()
    assert await rig.notifications.enqueue("paused-slot", utcnow()) == 0
    await rig.repo.set_setting("notifications_paused", False)
    assert await rig.notifications.enqueue("resumed-slot", utcnow()) == 1
    await rig.repo.set_setting("notifications_paused", True)
    assert await rig.notifications.dispatch() == 0
    await rig.repo.set_setting("notifications_paused", False)
    assert await rig.notifications.dispatch() == 1


async def test_failed_delivery_retry(rig):
    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    rig.sender.send.side_effect = DeliveryError("telegram_rate_limit", retry_after=120)
    assert await rig.notifications.dispatch() == 0
    async with rig.db.sessions() as session, session.begin():
        row = await session.scalar(select(Notification))
        assert row.status == "queued" and row.attempts == 1
        assert row.last_error == "telegram_rate_limit"
        assert row.scheduled_at > utcnow() + timedelta(seconds=100)
        row.scheduled_at = utcnow() - timedelta(seconds=1)
    rig.sender.send.side_effect = None
    assert await rig.notifications.dispatch() == 0  # Shared Telegram cooldown survives dispatches.
    await rig.repo.set_setting("telegram_retry_until", None)
    assert await rig.notifications.dispatch() == 1
    assert await rig.notifications.dispatch() == 0


async def test_bounded_permanent_failure(rig):
    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    rig.sender.send.side_effect = DeliveryError("forbidden", permanent=True)
    assert await rig.notifications.dispatch() == 0
    async with rig.db.sessions() as session:
        row = await session.scalar(select(Notification))
        assert row.status == "failed" and row.attempts == 1
    assert await rig.notifications.dispatch() == 0
    assert rig.sender.send.await_count == 1


async def test_provider_cooldown_does_not_burn_delivery_attempt(rig):
    from jobradar.providers.hh import ProviderCooldown

    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    rig.provider.refresh = AsyncMock(side_effect=ProviderCooldown(utcnow() + timedelta(minutes=10)))
    assert await rig.notifications.dispatch() == 0
    async with rig.db.sessions() as session:
        row = await session.scalar(select(Notification))
        assert row.status == "queued" and row.attempts == 0
        assert row.last_error == "provider_cooldown"
    rig.sender.send.assert_not_awaited()


async def test_stale_claim_recovered_after_restart(rig):
    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    async with rig.db.sessions() as session, session.begin():
        row = await session.scalar(select(Notification))
        row.status, row.attempts = "sending", 1
        row.claimed_at = utcnow() - timedelta(minutes=6)
    assert await rig.notifications.dispatch() == 1


async def test_recent_claim_not_resent(rig):
    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    async with rig.db.sessions() as session, session.begin():
        row = await session.scalar(select(Notification))
        row.status, row.attempts, row.claimed_at = "sending", 1, utcnow()
    assert await rig.notifications.dispatch() == 0


async def test_empty_pool_and_no_replay(rig):
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    assert await rig.notifications.enqueue("empty", utcnow()) == 0
    assert await rig.notifications.dispatch() == 0
    assert await rig.notifications.enqueue("missed", utcnow() - timedelta(hours=4)) == 0


async def test_closed_job_cancelled_before_send(rig):
    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    rig.provider.refresh = AsyncMock(return_value=None)
    assert await rig.notifications.dispatch() == 0
    rig.sender.send.assert_not_awaited()
    async with rig.db.sessions() as session:
        assert (await session.scalar(select(Notification))).status == "cancelled"


async def test_expired_queue_cancelled(rig):
    await rig.collector.run()
    await rig.notifications.enqueue("slot", utcnow())
    async with rig.db.sessions() as session, session.begin():
        row = await session.scalar(select(Notification))
        row.created_at = utcnow() - timedelta(hours=25)
    assert await rig.notifications.dispatch() == 0
    async with rig.db.sessions() as session:
        assert (await session.scalar(select(Notification))).status == "cancelled"


async def test_singleton_worker_lock(rig):
    async with rig.db.engine.connect() as first, rig.db.engine.connect() as second:
        try:
            assert await first.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK}
            )
            assert not await second.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK}
            )
        finally:
            await first.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK})
