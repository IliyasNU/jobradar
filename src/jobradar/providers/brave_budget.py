"""Persist and serialize every Brave request reservation before making HTTP calls.

A rolling 31-day limit also bounds every calendar month. Failed attempts remain
charged locally, conservatively, even when the upstream might not bill them.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from jobradar.config import Settings
from jobradar.models import ApplicationSetting
from jobradar.providers.hh import ProviderError

BUDGET_KEY = "brave_request_budget"
BUDGET_LOCK = 71924005
WINDOW = timedelta(days=31)


class BudgetState(BaseModel):
    requests: list[AwareDatetime] = Field(default_factory=list, max_length=1000)
    next_collection_at: AwareDatetime | None = None


def read_state(value) -> BudgetState:
    try:
        return BudgetState.model_validate(value)
    except ValidationError:
        # Never silently erase an unreadable counter and start spending again.
        raise ProviderError("Brave request budget is invalid; requests blocked") from None


class BraveBudget:
    def __init__(
        self, repo, settings: Settings, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ):
        self.repo, self.settings, self.clock = repo, settings, clock

    async def _reserve(self, *, collection: bool) -> datetime | None:
        async with self.repo.db.sessions() as session, session.begin():
            # Short database-only critical section, shared by API/worker processes.
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": BUDGET_LOCK})
            row = await session.get(ApplicationSetting, BUDGET_KEY)
            state = read_state(row.value if row else {})
            now = self.clock()
            state.requests = sorted(t for t in state.requests if t > now - WINDOW)
            if collection:
                if state.next_collection_at and state.next_collection_at > now:
                    return state.next_collection_at
                state.next_collection_at = now + timedelta(
                    hours=self.settings.brave_collection_interval_hours
                )
            else:
                if len(state.requests) >= self.settings.brave_request_limit:
                    return state.requests[0] + WINDOW
                state.requests.append(now)
            value = state.model_dump(mode="json")
            statement = insert(ApplicationSetting).values(
                key=BUDGET_KEY, value=value, updated_at=now
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["key"], set_={"value": value, "updated_at": now}
                )
            )
        # Commit must complete before the caller may issue an external request.
        return None

    async def reserve_request(self) -> datetime | None:
        return await self._reserve(collection=False)

    async def claim_collection(self) -> datetime | None:
        return await self._reserve(collection=True)

    async def status(self) -> dict:
        state = read_state(await self.repo.setting(BUDGET_KEY, {}))
        now = self.clock()
        recent = [t for t in state.requests if t > now - WINDOW]
        return {
            "window_days": 31,
            "request_limit": self.settings.brave_request_limit,
            "requests_reserved": len(recent),
            "remaining": max(0, self.settings.brave_request_limit - len(recent)),
            "next_collection_at": (
                state.next_collection_at.isoformat() if state.next_collection_at else None
            ),
            "collection_interval_hours": self.settings.brave_collection_interval_hours,
            "max_pages_per_query": self.settings.brave_search_max_pages,
        }
