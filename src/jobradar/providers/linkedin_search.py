"""Discover LinkedIn job links through the official Brave Web Search API only.

No request is ever made to LinkedIn. Search-index freshness/age is not a verified
vacancy publication date, and an indexed result may describe an old or closed job.
Refresh confirms only that the indexed link remains discoverable, not availability.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, ValidationError

from jobradar.config import Settings
from jobradar.providers.brave_budget import BraveBudget
from jobradar.providers.hh import (
    CooldownStore,
    ProviderCooldown,
    ProviderError,
    plain_text,
    retry_delay,
)
from jobradar.schemas import NormalizedVacancy

BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
COOLDOWN_KEY = "brave_search_retry_until"
SITE_QUERY = "site:linkedin.com/jobs/view/"


class LinkedInSearchCooldown(ProviderCooldown):
    def __init__(self, retry_at: datetime):
        super().__init__(retry_at)
        self.args = ("LinkedIn search deferred by request budget or upstream cooldown",)


class SearchResult(BaseModel):
    title: str = Field(min_length=1, max_length=20_000)
    url: str = Field(min_length=1, max_length=20_000)
    description: str | None = Field(default=None, max_length=100_000)
    extra_snippets: list[str] = Field(default_factory=list, max_length=20)


class SearchWeb(BaseModel):
    results: list[SearchResult] = Field(max_length=100)


class SearchQuery(BaseModel):
    more_results_available: bool = False


class SearchPage(BaseModel):
    query: SearchQuery
    web: SearchWeb | None = None


def canonical_job_url(value: str) -> tuple[str, str] | None:
    """Accept only HTTPS LinkedIn /jobs/view/ links with a numeric job identifier."""
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not (host == "linkedin.com" or host.endswith(".linkedin.com"))
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return None
        match = re.fullmatch(r"/jobs/view/(?:[^/]+-)?([0-9]{1,30})/?", parsed.path)
        if not match:
            return None
        external_id = match.group(1)
        return external_id, f"https://www.linkedin.com/jobs/view/{external_id}/"
    except (ValueError, TypeError):
        return None


class LinkedInSearchProvider:
    source = "linkedin_search"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        queries: list[str],
        cooldown_store: CooldownStore | None = None,
        *,
        max_pages: int | None = None,
        budget: BraveBudget | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        max_pages = settings.brave_search_max_pages if max_pages is None else max_pages
        if not 1 <= max_pages <= 3:
            raise ValueError("LinkedIn search max_pages must be between 1 and 3")
        if not queries or any(not q.strip() or len(q) > 350 for q in queries):
            raise ValueError("LinkedIn search requires nonempty queries of at most 350 characters")
        self.client, self.settings = client, settings
        self.queries = list(dict.fromkeys(q.strip() for q in queries))
        self.cooldown_store, self.max_pages, self.sleep = cooldown_store, max_pages, sleep
        self.retry_at: datetime | None = None
        self.skipped_until: datetime | None = None
        self.budget = budget

    async def _check_cooldown(self) -> None:
        if self.cooldown_store:
            saved = await self.cooldown_store.setting(COOLDOWN_KEY)
            if saved:
                try:
                    parsed = datetime.fromisoformat(saved)
                    if parsed.tzinfo is None:
                        raise ValueError("Cooldown must include timezone")
                    self.retry_at = max(self.retry_at, parsed) if self.retry_at else parsed
                except (ValueError, TypeError):
                    raise ProviderError("Brave Search invalid persisted cooldown") from None
        if self.retry_at and self.retry_at > datetime.now(UTC):
            raise LinkedInSearchCooldown(self.retry_at)

    async def _defer(self, delay: float) -> None:
        self.retry_at = datetime.now(UTC) + timedelta(seconds=delay)
        if self.cooldown_store:
            await self.cooldown_store.set_setting(COOLDOWN_KEY, self.retry_at.isoformat())
        raise LinkedInSearchCooldown(self.retry_at)

    def _freshness(self) -> str:
        if self.settings.vacancy_max_age_days == 7:
            return "pw"
        today = datetime.now(UTC).date()
        since = today - timedelta(days=self.settings.vacancy_max_age_days)
        return f"{since.isoformat()}to{today.isoformat()}"

    async def _search(self, query: str, offset: int, *, freshness: bool = True) -> SearchPage:
        if not self.settings.brave_search_api_key:
            raise ProviderError("Brave Search API key is not configured")
        await self._check_cooldown()
        params: dict[str, str | int] = {
            "q": f"{SITE_QUERY} {query}",
            "count": 20,
            "offset": offset,
            "text_decorations": "false",
            "extra_snippets": "false",
        }
        if freshness:
            params["freshness"] = self._freshness()
        headers = {
            "X-Subscription-Token": self.settings.brave_search_api_key.get_secret_value(),
            "Accept": "application/json",
        }
        for attempt in range(self.settings.http_attempts):
            await self.sleep(1.0)
            if self.budget is None:
                raise ProviderError("Brave Search persistent request budget is not configured")
            retry_at = await self.budget.reserve_request()
            if retry_at:
                raise LinkedInSearchCooldown(retry_at)
            try:
                response = await self.client.get(
                    BRAVE_ENDPOINT,
                    params=params,
                    headers=headers,
                    timeout=self.settings.http_timeout_seconds,
                    follow_redirects=False,
                )
            except httpx.TransportError:
                if attempt + 1 == self.settings.http_attempts:
                    raise ProviderError("Brave Search transport failure") from None
                await self.sleep(retry_delay(None, attempt))
                continue
            if response.status_code == 429:
                await self._defer(retry_delay(response.headers.get("Retry-After"), attempt))
            if response.status_code >= 500:
                if response.headers.get("Retry-After"):
                    await self._defer(retry_delay(response.headers["Retry-After"], attempt))
                if attempt + 1 == self.settings.http_attempts:
                    raise ProviderError("Brave Search temporarily unavailable")
                await self.sleep(retry_delay(None, attempt))
                continue
            if response.status_code != 200:
                # Auth failures and redirects are terminal. Never forward the API key elsewhere.
                raise ProviderError(f"Brave Search HTTP {response.status_code}")
            try:
                return SearchPage.model_validate(response.json())
            except (ValueError, ValidationError):
                raise ProviderError("Brave Search invalid response") from None
        raise ProviderError("Brave Search attempts exhausted")

    def normalize(self, result: SearchResult) -> NormalizedVacancy | None:
        link = canonical_job_url(result.url)
        if link is None:
            return None
        external_id, url = link
        title = plain_text(result.title)
        if not title:
            return None
        snippets = list(
            dict.fromkeys(
                text
                for raw in [result.description, *result.extra_snippets[:5]]
                if (text := plain_text(raw))
            )
        )
        excerpt = "\n".join(snippets)[:12_000]
        evidence = f"{title}\n{excerpt}"
        country = (
            "Kazakhstan" if re.search(r"\b(?:Kazakhstan|Казахстан)\b", evidence, re.I) else None
        )
        if re.search(r"\b(?:Astana|Астана)\b", evidence, re.I):
            location = "Astana"
        elif re.search(r"\b(?:Almaty|Алматы)\b", evidence, re.I):
            location = "Almaty"
        else:
            location = country
        remote = re.search(r"\bremote\b|удал[её]нн|дистанционн", evidence, re.I)
        negative_remote = re.search(r"\b(?:not|no)\s+remote\b|не\s+удал[её]нн", evidence, re.I)
        return NormalizedVacancy(
            source=self.source,
            external_id=external_id,
            title=title[:1000],
            company=None,
            location=location,
            country=country,
            employment_format="Remote" if remote and not negative_remote else None,
            description=(
                "Индексированный фрагмент Brave Search. Наличие и актуальность вакансии "
                "не подтверждены; дата публикации неизвестна.\n\n" + excerpt
            ),
            skills=[],
            url=url,
            published_at=None,
        )

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        if not self.settings.brave_search_api_key:
            raise ProviderError("Brave Search API key is not configured")
        if self.budget is None:
            raise ProviderError("Brave Search persistent request budget is not configured")
        await self._check_cooldown()
        # Diagnostics only: a run inside the 24-hour schedule is "not due", not a success.
        self.skipped_until = await self.budget.claim_collection()
        if self.skipped_until:
            return
        seen: set[str] = set()
        for query in self.queries:
            for offset in range(self.max_pages):
                page = await self._search(query, offset)
                results = page.web.results if page.web else []
                for result in results:
                    vacancy = self.normalize(result)
                    if vacancy and vacancy.external_id not in seen:
                        seen.add(vacancy.external_id)
                        yield vacancy
                if not results or not page.query.more_results_available:
                    break

    async def refresh(self, external_id: str) -> NormalizedVacancy:
        if not re.fullmatch(r"[0-9]{1,30}", external_id):
            raise ProviderError("Invalid LinkedIn job identifier")
        # Do not apply index freshness here: disappearance is not proof a vacancy closed.
        page = await self._search(f'"{external_id}"', 0, freshness=False)
        for result in page.web.results if page.web else []:
            vacancy = self.normalize(result)
            if vacancy and vacancy.external_id == external_id:
                return vacancy
        raise ProviderError("LinkedIn indexed result unavailable; vacancy status unknown")
