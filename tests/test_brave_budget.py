import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from jobradar.config import Settings
from jobradar.providers.brave_budget import BUDGET_KEY, BraveBudget
from jobradar.providers.hh import ProviderError

pytestmark = pytest.mark.integration


async def test_shared_request_limit_is_atomic_across_instances_and_restart(rig):
    now = datetime(2026, 12, 11, tzinfo=UTC)
    settings = rig.settings.model_copy(update={"brave_request_limit": 5})
    guards = [BraveBudget(rig.repo, settings, clock=lambda: now) for _ in range(12)]
    results = await asyncio.gather(*(guard.reserve_request() for guard in guards))
    assert results.count(None) == 5
    assert all(t is None or t == now + timedelta(days=31) for t in results)
    restarted = BraveBudget(rig.repo, settings, clock=lambda: now)
    assert await restarted.reserve_request() == now + timedelta(days=31)
    assert (await restarted.status())["requests_reserved"] == 5


async def test_rolling_limit_does_not_reset_at_month_boundary(rig):
    now = datetime(2026, 12, 31, 23, tzinfo=UTC)
    settings = rig.settings.model_copy(update={"brave_request_limit": 1})
    guard = BraveBudget(rig.repo, settings, clock=lambda: now)
    assert await guard.reserve_request() is None
    now += timedelta(hours=2)
    assert await BraveBudget(rig.repo, settings, clock=lambda: now).reserve_request() == (
        datetime(2027, 1, 31, 23, tzinfo=UTC)
    )
    now = datetime(2027, 1, 31, 23, tzinfo=UTC)
    assert await guard.reserve_request() is None
    assert (await guard.status())["requests_reserved"] == 1


async def test_daily_collection_is_claimed_once_and_survives_restart(rig):
    now = datetime(2026, 12, 11, tzinfo=UTC)
    guards = [BraveBudget(rig.repo, rig.settings, clock=lambda: now) for _ in range(6)]
    claims = await asyncio.gather(*(guard.claim_collection() for guard in guards))
    assert claims.count(None) == 1
    status = await guards[0].status()
    assert status["requests_reserved"] == 0
    now += timedelta(hours=23)
    restarted = BraveBudget(rig.repo, rig.settings, clock=lambda: now)
    assert await restarted.claim_collection() == now + timedelta(hours=1)
    now += timedelta(hours=1)
    assert await restarted.claim_collection() is None


@pytest.mark.parametrize(
    "state", [None, {"requests": ["not-a-date"]}, {"requests": ["2026-12-11"]}]
)
async def test_invalid_persisted_state_never_resets_the_budget(rig, state):
    await rig.repo.set_setting(BUDGET_KEY, state)
    guard = BraveBudget(rig.repo, rig.settings)
    with pytest.raises(ProviderError, match="requests blocked"):
        await guard.reserve_request()
    assert await rig.repo.setting(BUDGET_KEY) == state


def test_limits_cannot_exceed_free_tier_margin(settings):
    values = settings.model_dump() | {"brave_request_limit": 801}
    with pytest.raises(ValidationError, match="brave_request_limit"):
        Settings(_env_file=None, **values)
