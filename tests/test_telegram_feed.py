"""Telegram browsing, automatic delivery and repeat collections share one history."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from jobradar.matching import Match
from jobradar.models import Notification, utcnow
from jobradar.repository import Repository
from jobradar.telegram import Commands

pytestmark = pytest.mark.integration


async def test_three_sent_jobs_never_cycle_and_history_is_explicit(rig, vacancy):
    for i in range(3):
        job = vacancy.model_copy(update={"external_id": str(i), "company": f"Employer {i}"})
        await rig.repo.upsert(job, rig.matcher.evaluate(job))
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    assert await rig.notifications.enqueue("three", utcnow()) == 3
    assert await rig.notifications.dispatch() == 3
    rig.sender.send.reset_mock()
    restarted = Commands(Repository(rig.db, rig.settings), rig.sender)
    for command in ("random", "latest", "best", "search"):
        await restarted.execute(command, "Python")
        assert "пока нет" in rig.sender.send_text.await_args.args[0]
    rig.sender.send.assert_not_awaited()
    await restarted.execute("history")
    assert rig.sender.send.await_count == 3
    await rig.collector.run()
    await restarted.execute("latest")
    assert rig.sender.send.await_count == 4
    await rig.collector.run()
    await restarted.execute("best")
    assert rig.sender.send.await_count == 4


async def test_rapid_buttons_and_queued_alert_only_send_once(rig):
    await rig.collector.run()
    assert await rig.notifications.enqueue("race", utcnow()) == 1
    rig.provider.refresh = AsyncMock()
    commands = Commands(rig.repo, rig.sender)
    await asyncio.gather(*(commands.execute(c) for c in ("best", "random", "latest")))
    assert await rig.notifications.dispatch() == 0
    rig.sender.send.assert_awaited_once()
    rig.provider.refresh.assert_not_awaited()
    async with rig.db.sessions() as session:
        notice = await session.scalar(select(Notification))
        assert (notice.status, notice.last_error, notice.attempts) == (
            "cancelled",
            "already_seen",
            0,
        )


async def test_view_while_refreshing_suppresses_delivery(rig, vacancy):
    await rig.collector.run()
    await rig.notifications.enqueue("inflight", utcnow())

    async def refresh(_):
        await Commands(rig.repo, rig.sender).execute("random")
        return vacancy

    rig.provider.refresh = refresh
    assert await asyncio.wait_for(rig.notifications.dispatch(), timeout=6) == 0
    rig.sender.send.assert_awaited_once()
    assert await rig.repo.random() is None


async def test_lower_scores_need_explicit_tap_and_respect_profile(rig, vacancy):
    from jobradar.preferences import VacancyFilters

    profile = VacancyFilters(categories=["backend"], place="astana", no_experience=True)
    await rig.repo.set_preferences(profile)
    for i, change in enumerate(
        [
            {},
            {"location": "Almaty"},
            {"title": "ML Engineer Intern"},
            {"experience_requirement": "1 year required"},
        ]
    ):
        await rig.repo.upsert(
            vacancy.model_copy(update={"external_id": str(i), **change}), Match(65, "test", True)
        )
    commands = Commands(rig.repo, rig.sender)
    await commands.execute("best")
    rig.sender.send.assert_not_awaited()
    button = rig.sender.send_text.await_args.args[1].inline_keyboard[0][0]
    assert button.callback_data == "similar"
    await commands.execute(button.callback_data)
    await commands.execute("similar")
    rig.sender.send.assert_awaited_once()
    assert rig.sender.send.await_args.args[0].external_id == "0"
    assert await rig.repo.preferences() == profile


async def test_new_source_copy_of_opened_job_stays_seen(rig, vacancy):
    await rig.collector.run()
    commands = Commands(rig.repo, rig.sender)
    await commands.execute("search", "Python")
    await rig.repo.upsert(
        vacancy.model_copy(update={"source": "telegram", "external_id": "other"}),
        Match(95, "test", True),
    )
    await rig.repo.deactivate(vacancy.source, vacancy.external_id)
    await commands.execute("best")
    await commands.execute("random")
    rig.sender.send.assert_awaited_once()
