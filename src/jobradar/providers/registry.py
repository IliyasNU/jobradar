import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx

from jobradar.config import Settings
from jobradar.db import TELEGRAM_SESSION_LOCK, transaction_lock
from jobradar.matching import Matcher
from jobradar.models import Vacancy, utcnow
from jobradar.providers import VacancyProvider
from jobradar.providers.brave_budget import BraveBudget
from jobradar.providers.hh import HeadHunterProvider, ProviderCooldown, ProviderError
from jobradar.repository import Repository
from jobradar.schemas import NormalizedVacancy
from jobradar.search import SearchConfig
from jobradar.sources import channel_name, load_sources

log = logging.getLogger(__name__)
HEALTH_KEY = "source_health"
# Scheduler ticks are not exact; a source due a few minutes later is collected on this tick.
DUE_SLACK = timedelta(minutes=5)
MAX_BACKOFF = timedelta(hours=24)


def parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


class ProviderRegistry:
    def __init__(
        self, client: httpx.AsyncClient, settings: Settings, search: SearchConfig, repo: Repository
    ):
        self.client, self.settings, self.search, self.repo = client, settings, search, repo
        self.providers: dict[str, VacancyProvider] = {}
        self.configs: dict[str, Any] = {}
        # None means "every collection run"; the provider may still apply its own schedule.
        self.intervals: dict[str, timedelta | None] = {}
        self.last_results: dict[str, dict] = {}
        self.brave_budget = BraveBudget(repo, settings)

    async def channels(self) -> list[str]:
        configured = load_sources(self.settings.sources_config).telegram_channels
        saved = await self.repo.setting("telegram_channels")
        return configured if saved is None else [channel_name(item) for item in saved]

    async def change_channel(self, value: str, *, remove: bool = False) -> list[str]:
        value = channel_name(value)
        current = await self.channels()
        if remove:
            current = [item for item in current if item != value]
        elif value not in current:
            if len(current) >= 100:
                raise ValueError("Maximum 100 channels")
            current.append(value)
        await self.repo.set_setting("telegram_channels", current)
        return current

    def _reuse(self, source: str, config: Any, factory) -> VacancyProvider:
        # Keep a provider (and its in-memory pacing) unless its configuration changed.
        current = self.providers.get(source)
        if current is not None and self.configs.get(source, config) == config:
            return current
        return factory()

    async def reload(self) -> None:
        from jobradar.providers.ats import ATSProvider
        from jobradar.providers.feeds import HimalayasProvider, JobicyProvider, RssProvider
        from jobradar.providers.linkedin_search import LinkedInSearchProvider
        from jobradar.providers.telegram_channels import TelegramChannelProvider
        from jobradar.providers.youngjunior import YoungJuniorProvider

        config = load_sources(self.settings.sources_config)
        result: dict[str, VacancyProvider] = {}
        configs: dict[str, Any] = {}
        intervals: dict[str, timedelta | None] = {}
        if config.headhunter_enabled:
            result["hh"] = self._reuse(
                "hh",
                None,
                lambda: HeadHunterProvider(
                    self.client, self.settings, self.search, cooldown_store=self.repo
                ),
            )
            intervals["hh"] = None
        for company in config.company_boards:
            if not company.enabled:
                continue
            source = company.source
            configs[source] = company
            result[source] = self._reuse(
                source,
                company,
                lambda company=company: ATSProvider(
                    self.client,
                    self.settings,
                    company.kind,
                    company.board,
                    company.company,
                    cooldown_store=self.repo,
                    country=company.country,
                    url=str(company.url) if company.url else None,
                    post_type=company.post_type,
                ),
            )
            intervals[source] = timedelta(hours=company.interval_hours)
        kinds = {
            "himalayas": HimalayasProvider,
            "jobicy": JobicyProvider,
            "rss": RssProvider,
            "youngjunior": YoungJuniorProvider,
        }
        for feed in config.job_feeds:
            if not feed.enabled:
                continue
            configs[feed.source] = feed
            result[feed.source] = self._reuse(
                feed.source,
                feed,
                lambda feed=feed: kinds[feed.kind](
                    self.client, self.settings, feed, cooldown_store=self.repo
                ),
            )
            intervals[feed.source] = timedelta(hours=feed.interval_hours)
        channels = await self.channels()
        if channels and all(
            (
                self.settings.telegram_api_id,
                self.settings.telegram_api_hash,
                self.settings.telegram_session,
            )
        ):
            result["telegram"] = TelegramChannelProvider(
                self.settings,
                channels,
                cooldown_store=self.repo,
                session_guard=lambda: transaction_lock(self.repo.db, TELEGRAM_SESSION_LOCK),
            )
            intervals["telegram"] = None
        if config.linkedin_search_enabled and self.settings.brave_search_api_key:
            # The provider enforces the shared Brave budget and its own 24-hour schedule.
            result["linkedin_search"] = LinkedInSearchProvider(
                self.client,
                self.settings,
                config.linkedin_queries,
                cooldown_store=self.repo,
                budget=self.brave_budget,
            )
            intervals["linkedin_search"] = None
        self.providers, self.configs, self.intervals = result, configs, intervals

    async def health(self) -> dict[str, dict]:
        value = await self.repo.setting(HEALTH_KEY, {})
        return value if isinstance(value, dict) else {}

    async def _save_health(self, source: str, entry: dict) -> None:
        current = await self.health()
        current[source] = entry
        await self.repo.set_setting(HEALTH_KEY, current)

    async def record_outcome(self, outcome: dict[str, dict[str, int]]) -> None:
        """Merge the collector's per-source storage counts into the diagnostics."""
        current = await self.health()
        now = utcnow().isoformat()
        for source in self.last_results:
            counts = outcome.get(source, {})
            entry = current.setdefault(source, {})
            entry.update(
                stored=counts.get("stored", 0),
                new=counts.get("new", 0),
                new_matching=counts.get("new_matching", 0),
                duplicates=counts.get("duplicates", 0),
                rejected={
                    key.removeprefix("rejected:"): value
                    for key, value in counts.items()
                    if key.startswith("rejected:")
                },
            )
            if counts.get("new_matching"):
                entry["last_new_matching_at"] = now
        await self.repo.set_setting(HEALTH_KEY, current)

    async def status(self) -> dict:
        config = load_sources(self.settings.sources_config)
        telegram_configured = all(
            (
                self.settings.telegram_api_id,
                self.settings.telegram_api_hash,
                self.settings.telegram_session,
            )
        )
        return {
            "headhunter": {
                "enabled": config.headhunter_enabled,
                "token_configured": bool(self.settings.hh_access_token),
            },
            "telegram": {
                "channels": await self.channels(),
                "account_reader_configured": telegram_configured,
                "bot_channel_posts": "requires bot membership in each channel",
            },
            "companies": [company.model_dump(mode="json") for company in config.company_boards],
            "feeds": [feed.model_dump(mode="json") for feed in config.job_feeds],
            "linkedin": {
                "enabled": config.linkedin_search_enabled,
                "search_key_configured": bool(self.settings.brave_search_api_key),
                "mode": "public web index; availability not verified",
                "budget": await self.brave_budget.status(),
            },
            "last_collection": await self.repo.setting("source_results", {}),
            "health": await self.health(),
        }

    def _due(self, entry: dict, now: datetime) -> bool:
        next_at = parse_time(entry.get("next_attempt_at"))
        return next_at is None or next_at - DUE_SLACK <= now

    def _next_attempt(
        self, source: str, started: datetime, entry: dict, error: Exception | None
    ) -> datetime | None:
        if isinstance(error, ProviderCooldown):
            return error.retry_at
        interval = self.intervals.get(source)
        if error is None:
            return started + interval if interval else None
        failures = entry.get("consecutive_failures", 1)
        if failures < 2:
            return None  # A single failure is retried on the next run.
        # Persistent failures (403, removed boards, outages) back off instead of hammering.
        base = max(interval or timedelta(hours=1), timedelta(hours=1))
        return started + min(base * 2 ** (failures - 2), MAX_BACKOFF)

    async def _stream(self, source: str, provider: VacancyProvider) -> AsyncIterator:
        """Yield the provider's items, failing it once its own time exceeds the budget.

        Only time spent inside the provider counts: storing yielded items is excluded.
        """
        stream = provider.collect()
        budget = float(self.settings.source_timeout_seconds)
        loop = asyncio.get_running_loop()
        try:
            while True:
                if budget <= 0:
                    raise ProviderError("Source collection time limit exceeded")
                started = loop.time()
                limit = asyncio.timeout(budget)
                try:
                    async with limit:
                        item = await anext(stream)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    if limit.expired():
                        raise ProviderError("Source collection time limit exceeded") from None
                    raise
                budget -= loop.time() - started
                yield item
        finally:
            await stream.aclose()

    async def collect(self, *, force: bool = False) -> AsyncIterator[NormalizedVacancy]:
        """Collect due sources one at a time; one failing source never stops the others.

        force ignores per-source intervals only. Cooldowns, Retry-After and the Brave budget
        live inside the providers and still apply.
        """
        await self.reload()
        self.last_results = {}
        attempted = successful = 0
        health = await self.health()
        for source, provider in self.providers.items():
            previous = health.get(source, {})
            now = utcnow()
            # Aggregators with rate terms keep their interval even on a forced run.
            strict = getattr(provider, "strict_interval", False) is True
            if (not force or strict) and not self._due(previous, now):
                continue
            attempted += 1
            count, seen, error = 0, set(), None
            try:
                async for vacancy in self._stream(source, provider):
                    seen.add(vacancy.external_id)
                    if vacancy.published_at and vacancy.published_at < utcnow() - timedelta(
                        days=self.settings.vacancy_max_age_days,
                    ):
                        continue
                    count += 1
                    yield vacancy
                successful += 1
                errors = getattr(provider, "errors", {})
                self.last_results[source] = {
                    "status": "partial" if errors else "ok",
                    "collected": count,
                    "completed_at": utcnow().isoformat(),
                }
                if errors:
                    self.last_results[source]["channels"] = provider.channel_results
                if (
                    getattr(provider, "complete_snapshot", False) is True
                    and not getattr(provider, "truncated", False)
                    and seen
                ):
                    # Every yielded item was already stored; the rest have left the board.
                    closed = await self.repo.deactivate_missing(source, seen)
                    if closed:
                        log.info("source_closed_postings source=%s count=%s", source, closed)
            except Exception as exc:
                error = exc
                self.last_results[source] = {
                    "status": "failed",
                    "collected": count,
                    "error_type": type(exc).__name__,
                }
                if isinstance(exc, ProviderError):
                    self.last_results[source]["detail"] = str(exc)
                log.warning("source_failed source=%s error_type=%s", source, type(exc).__name__)
            await self.repo.set_setting("source_results", self.last_results)
            entry = await self._health_entry(source, provider, previous, now, count, error)
            entry["fetched"] = len(seen)  # Before the age filter; collected is after it.
            await self._save_health(source, entry)
        if attempted and not successful:
            raise ProviderError("No configured collection source completed successfully")

    async def _health_entry(
        self,
        source: str,
        provider: VacancyProvider,
        previous: dict,
        started: datetime,
        count: int,
        error: Exception | None,
    ) -> dict:
        entry = {
            key: previous[key]
            for key in ("last_success_at", "last_new_matching_at", "last_error")
            if key in previous
        }
        entry.update(last_attempt_at=started.isoformat(), collected=count)
        if error is None:
            skipped = getattr(provider, "skipped_until", None)
            entry.update(
                status="not_due" if skipped else self.last_results[source]["status"],
                consecutive_failures=0,
            )
            if not skipped:
                entry["last_success_at"] = utcnow().isoformat()
        else:
            entry.update(
                status="cooldown" if isinstance(error, ProviderCooldown) else "failed",
                consecutive_failures=previous.get("consecutive_failures", 0) + 1,
                last_error=(
                    str(error)[:200] if isinstance(error, ProviderError) else type(error).__name__
                ),
                last_error_at=utcnow().isoformat(),
            )
        next_at = self._next_attempt(source, started, entry, error)
        if source == "linkedin_search":
            budget = await self.brave_budget.status()
            next_at = parse_time(budget.get("next_collection_at")) or next_at
        entry["next_attempt_at"] = next_at.isoformat() if next_at else None
        return entry

    async def refresh_vacancy(self, vacancy: Vacancy) -> NormalizedVacancy | None:
        await self.reload()
        from jobradar.providers.feeds import StoredCopy

        provider = self.providers.get(vacancy.source)
        if provider is not None:
            fresh = await provider.refresh(vacancy.external_id)
            if isinstance(fresh, StoredCopy):
                # Feeds list only recent items: keep the stored copy, never invent closure.
                return NormalizedVacancy.model_validate(vacancy, from_attributes=True)
            return fresh
        if vacancy.source == "telegram":
            # Bot API can receive new/edited posts, but cannot read arbitrary channel history.
            # Use the last received update until account access is configured.
            channels = await self.channels()
            username = urlparse(vacancy.url).path.strip("/").split("/")[0].lower()
            channel_id = vacancy.external_id.split(":", 1)[0]
            if username not in channels and channel_id not in channels:
                raise ProviderError("Telegram channel is no longer configured")
            return NormalizedVacancy.model_validate(vacancy, from_attributes=True)
        raise ProviderError("Source is disabled or not configured")

    async def ingest_channel_post(self, message, matcher: Matcher) -> bool:
        from jobradar.providers.telegram_channels import normalize_channel_post

        channels = await self.channels()
        username = (message.chat.username or "").lower()
        if username not in channels and str(message.chat.id) not in channels:
            return False
        vacancy = normalize_channel_post(message)
        if vacancy is None:
            await self.repo.deactivate("telegram", f"{message.chat.id}:{message.message_id}")
            return False
        match = matcher.evaluate(vacancy)
        if match.eligible and match.score >= self.settings.storage_min_score:
            await self.repo.upsert(vacancy, match)
            await self.repo.set_setting("last_successful_collection", utcnow().isoformat())
            await self.repo.set_setting("telegram_last_post", utcnow().isoformat())
            return True
        await self.repo.deactivate(vacancy.source, vacancy.external_id)
        return False
