import logging
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from jobradar.collection import Collector
from jobradar.db import DELIVERY_LOCK, QUEUE_LOCK, transaction_lock
from jobradar.matching import Matcher
from jobradar.models import Notification, NotificationSlot, Vacancy, VacancyView, utcnow
from jobradar.providers import VacancyProvider
from jobradar.providers.hh import ProviderCooldown
from jobradar.repository import Repository

log = logging.getLogger(__name__)


class DeliveryError(Exception):
    def __init__(self, code: str, retry_after: float | None = None, permanent: bool = False):
        super().__init__(code)
        self.code, self.retry_after, self.permanent = code, retry_after, permanent


class VacancySender(Protocol):
    async def send(self, vacancy: Vacancy) -> None: ...


class NotificationService:
    def __init__(
        self,
        repo: Repository,
        collector: Collector,
        provider: VacancyProvider,
        matcher: Matcher,
        sender: VacancySender,
    ):
        self.repo, self.collector, self.provider = repo, collector, provider
        self.matcher, self.sender = matcher, sender

    async def enqueue(self, slot_id: str, slot_time: datetime) -> int:
        # Cron invocations get a stable local minute + UTC offset; missed windows aren't replayed.
        if abs((utcnow() - slot_time).total_seconds()) > 300:
            return 0
        if not await self.repo.paused() and not await self.repo.collection_recent():
            try:
                await self.collector.run()
            except Exception:
                log.warning("notification_collection_unavailable")
        async with transaction_lock(self.repo.db, QUEUE_LOCK) as session:
            if session is None:
                return 0
            inserted = await session.scalar(
                insert(NotificationSlot)
                .values(
                    id=slot_id,
                    outcome="pending",
                )
                .on_conflict_do_nothing()
                .returning(NotificationSlot.id)
            )
            if not inserted:
                return 0
            slot = await session.get(NotificationSlot, slot_id)
            if await self.repo.paused():
                slot.outcome = "paused"
                return 0
            if not await self.repo.collection_recent():
                slot.outcome = "stale_collection"
                return 0
            # Any lifetime reservation of the same posting (from any source) or any view
            # prevents another slot reserving it again.
            reserved, viewed = self.repo.group_notified(), self.repo.group_viewed()
            preferences = await self.repo.preferences()
            minimum = max(self.repo.settings.min_relevance_score, preferences.minimum_score)
            rows = list(
                await session.scalars(
                    select(Vacancy)
                    .where(
                        *self.repo.eligible(minimum, preferences=preferences),
                        ~reserved,
                        ~viewed,
                    )
                    .order_by(
                        func.floor(Vacancy.relevance_score / 5).desc(),
                        func.random(),
                    )
                    .limit(self.repo.settings.max_notifications_per_run)
                )
            )
            for vacancy in rows:
                await session.execute(
                    insert(Notification)
                    .values(
                        vacancy_id=vacancy.id,
                        slot_id=slot_id,
                        scheduled_at=slot_time,
                        status="queued",
                    )
                    .on_conflict_do_update(
                        constraint="uq_notification_vacancy_type",
                        set_={
                            "slot_id": slot_id,
                            "scheduled_at": slot_time,
                            "status": "queued",
                            "attempts": 0,
                            "last_error": None,
                            "claimed_at": None,
                            "created_at": utcnow(),
                        },
                        where=(Notification.status == "cancelled")
                        & (Notification.last_error == "filters_changed"),
                    )
                )
            slot.outcome = "queued" if rows else "empty"
            return len(rows)

    async def dispatch(self) -> int:
        # A cross-process advisory lock covers network IO. Durable claims survive crashes.
        async with transaction_lock(self.repo.db, DELIVERY_LOCK) as guard:
            if guard is None or await self.repo.paused():
                return 0
            retry_until = await self.repo.setting("telegram_retry_until")
            if retry_until and datetime.fromisoformat(retry_until) > utcnow():
                return 0
            delivered = 0
            for _ in range(30):
                if await self.repo.paused():
                    break
                now = utcnow()
                async with self.repo.db.sessions() as session, session.begin():
                    row = await session.scalar(
                        select(Notification)
                        .where(
                            ((Notification.status == "queued") & (Notification.scheduled_at <= now))
                            | (
                                (Notification.status == "sending")
                                & (Notification.claimed_at < now - timedelta(minutes=5))
                            ),
                        )
                        .order_by(Notification.scheduled_at, Notification.id)
                        .with_for_update(skip_locked=True)
                        .limit(1)
                    )
                    if row is None:
                        break
                    vacancy = await session.get(Vacancy, row.vacancy_id)
                    if (
                        row.created_at
                        < now - timedelta(hours=self.repo.settings.outbox_max_age_hours)
                        or not vacancy.is_active
                        or (vacancy.published_at or vacancy.collected_at)
                        < now - timedelta(days=self.repo.settings.vacancy_max_age_days)
                    ):
                        row.status, row.last_error = "cancelled", "expired_or_inactive"
                        continue
                    if row.attempts >= self.repo.settings.outbox_max_attempts:
                        row.status, row.last_error = "failed", "attempt_limit"
                        continue
                    if not await self.repo.matches_preferences(vacancy, automatic=True):
                        row.status, row.last_error = "cancelled", "filters_changed"
                        continue
                    # Hidden, opened or delivered through another copy after enqueueing.
                    if await self.repo.already_seen(vacancy.id):
                        row.status, row.last_error = "cancelled", "already_seen"
                        continue
                    row.status, row.claimed_at = "sending", now
                    row.attempts += 1
                    notification_id, attempts = row.id, row.attempts
                try:
                    # Revalidate availability/score before sending an old queue entry.
                    refresh = getattr(self.provider, "refresh_vacancy", None)
                    fresh = (
                        await refresh(vacancy)
                        if refresh
                        else (await self.provider.refresh(vacancy.external_id))
                    )
                    match = self.matcher.evaluate(fresh) if fresh else None
                    if (
                        not fresh
                        or not match.eligible
                        or match.score < self.repo.settings.min_relevance_score
                        or (
                            fresh.published_at is not None
                            and fresh.published_at
                            < utcnow()
                            - timedelta(
                                days=self.repo.settings.vacancy_max_age_days,
                            )
                        )
                    ):
                        await self.repo.deactivate(vacancy.source, vacancy.external_id)
                        async with self.repo.db.sessions() as session, session.begin():
                            row = await session.get(Notification, notification_id)
                            row.status, row.last_error = "cancelled", "no_longer_eligible"
                        continue
                    await self.repo.upsert(fresh, match)
                    async with self.repo.db.sessions() as session:
                        vacancy = await session.get(Vacancy, vacancy.id)
                    # Filters may change while a provider refresh is in flight.
                    if not await self.repo.matches_preferences(vacancy, automatic=True):
                        async with self.repo.db.sessions() as session, session.begin():
                            row = await session.get(Notification, notification_id)
                            row.status, row.last_error = "cancelled", "filters_changed"
                            row.attempts -= 1
                        continue
                    if await self.repo.already_seen(vacancy.id):
                        async with self.repo.db.sessions() as session, session.begin():
                            row = await session.get(Notification, notification_id)
                            row.status, row.last_error = "cancelled", "already_seen"
                            row.attempts -= 1
                        continue
                    # Pause can be requested during provider IO.
                    if await self.repo.paused():
                        async with self.repo.db.sessions() as session, session.begin():
                            row = await session.get(Notification, notification_id)
                            row.status, row.attempts = "queued", row.attempts - 1
                        break
                    await self.sender.send(vacancy)
                except Exception as exc:
                    if isinstance(exc, ProviderCooldown):
                        async with self.repo.db.sessions() as session, session.begin():
                            row = await session.get(Notification, notification_id)
                            row.status, row.last_error = "queued", "provider_cooldown"
                            row.attempts -= 1
                            row.scheduled_at = exc.retry_at
                        break
                    code = exc.code if isinstance(exc, DeliveryError) else type(exc).__name__
                    permanent = isinstance(exc, DeliveryError) and exc.permanent
                    delay = min(3600, 30 * 2 ** (attempts - 1))
                    if isinstance(exc, DeliveryError) and exc.retry_after:
                        delay = max(delay, exc.retry_after)
                    async with self.repo.db.sessions() as session, session.begin():
                        row = await session.get(Notification, notification_id)
                        row.status = (
                            "failed"
                            if permanent or attempts >= self.repo.settings.outbox_max_attempts
                            else "queued"
                        )
                        row.last_error = code[:200]
                        row.scheduled_at = utcnow() + timedelta(seconds=delay)
                    log.warning("delivery_failed error_type=%s", code)
                    # Telegram flood limits apply to subsequent messages too.
                    if isinstance(exc, DeliveryError) and exc.retry_after:
                        await self.repo.set_setting(
                            "telegram_retry_until",
                            (utcnow() + timedelta(seconds=exc.retry_after)).isoformat(),
                        )
                        break
                    continue
                # If persistence fails after send succeeds, leave the durable sending claim.
                # Recovery can resend after 5 min: Telegram has no exactly-once transaction.
                async with self.repo.db.sessions() as session, session.begin():
                    row = await session.get(Notification, notification_id)
                    row.status, row.sent_at, row.last_error = "sent", utcnow(), None
                    await session.execute(
                        insert(VacancyView)
                        .values(
                            vacancy_id=vacancy.id,
                            view_type="automatic",
                            viewed_at=utcnow(),
                        )
                        .on_conflict_do_nothing()
                    )
                await self.repo.set_setting("last_successful_broadcast", utcnow().isoformat())
                delivered += 1
            return delivered
