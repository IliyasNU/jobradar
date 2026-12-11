import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from urllib.parse import urlparse

import httpx

from jobradar.config import Settings
from jobradar.matching import Matcher
from jobradar.models import Vacancy, utcnow
from jobradar.providers import VacancyProvider
from jobradar.providers.brave_budget import BraveBudget
from jobradar.providers.hh import HeadHunterProvider, ProviderError
from jobradar.repository import Repository
from jobradar.schemas import NormalizedVacancy
from jobradar.search import SearchConfig
from jobradar.sources import channel_name, load_sources

log = logging.getLogger(__name__)


class ProviderRegistry:
    def __init__(
        self, client: httpx.AsyncClient, settings: Settings, search: SearchConfig, repo: Repository
    ):
        self.client, self.settings, self.search, self.repo = client, settings, search, repo
        self.providers: dict[str, VacancyProvider] = {}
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

    async def reload(self) -> None:
        from jobradar.providers.ats import ATSProvider
        from jobradar.providers.linkedin_search import LinkedInSearchProvider
        from jobradar.providers.telegram_channels import TelegramChannelProvider

        config = load_sources(self.settings.sources_config)
        result: dict[str, VacancyProvider] = {}
        if config.headhunter_enabled:
            result["hh"] = self.providers.get("hh") or HeadHunterProvider(
                self.client,
                self.settings,
                self.search,
                cooldown_store=self.repo,
            )
        for company in config.company_boards:
            source = f"{company.kind}:{company.board}"
            result[source] = self.providers.get(source) or ATSProvider(
                self.client,
                self.settings,
                company.kind,
                company.board,
                company.company,
                cooldown_store=self.repo,
            )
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
            )
        if config.linkedin_search_enabled and self.settings.brave_search_api_key:
            result["linkedin_search"] = LinkedInSearchProvider(
                self.client,
                self.settings,
                config.linkedin_queries,
                cooldown_store=self.repo,
                budget=self.brave_budget,
            )
        self.providers = result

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
            "companies": [company.model_dump() for company in config.company_boards],
            "linkedin": {
                "enabled": config.linkedin_search_enabled,
                "search_key_configured": bool(self.settings.brave_search_api_key),
                "mode": "public web index; availability not verified",
                "budget": await self.brave_budget.status(),
            },
            "last_collection": await self.repo.setting("source_results", {}),
        }

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        await self.reload()
        self.last_results = {}
        successful = 0
        for source, provider in self.providers.items():
            count = 0
            try:
                async for vacancy in provider.collect():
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
            except Exception as exc:
                self.last_results[source] = {
                    "status": "failed",
                    "collected": count,
                    "error_type": type(exc).__name__,
                }
                if isinstance(exc, ProviderError):
                    self.last_results[source]["detail"] = str(exc)
                log.warning("source_failed source=%s error_type=%s", source, type(exc).__name__)
            await self.repo.set_setting("source_results", self.last_results)
        if not successful:
            raise ProviderError("No configured collection source completed successfully")

    async def refresh_vacancy(self, vacancy: Vacancy) -> NormalizedVacancy | None:
        await self.reload()
        provider = self.providers.get(vacancy.source)
        if provider is not None:
            return await provider.refresh(vacancy.external_id)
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
