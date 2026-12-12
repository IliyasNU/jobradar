import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, ValidationError

from jobradar.config import Settings
from jobradar.schemas import NormalizedVacancy
from jobradar.search import SearchConfig

log = logging.getLogger(__name__)


class ProviderError(Exception):
    """Safe public exception, never contains a token or response body."""


class ProviderCooldown(ProviderError):
    def __init__(self, retry_at: datetime, message: str = "Source cooldown active"):
        super().__init__(message)
        self.retry_at = retry_at


class CooldownStore(Protocol):
    async def setting(self, key: str, default: Any = None) -> Any: ...

    async def set_setting(self, key: str, value: Any) -> None: ...


class Page(BaseModel):
    items: list[dict[str, Any]]
    pages: int = Field(ge=0)
    page: int = Field(ge=0)
    found: int = Field(ge=0)


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(value: str | None) -> str | None:
    if not value:
        return None
    parser = TextExtractor()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())[:100_000]


def retry_delay(header: str | None, attempt: int) -> float:
    if header:
        try:
            seconds = float(header)
            if math.isfinite(seconds):
                return max(1.0, seconds)
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds()
                return max(1.0, seconds)
            except (ValueError, TypeError, OverflowError):
                pass
    return min(30.0, 2.0**attempt)


class HeadHunterProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        search: SearchConfig,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
    ):
        self.client, self.settings, self.search, self.sleep = client, settings, search, sleep
        self.kz_areas: set[str] | None = None
        self.cooldown_store = cooldown_store
        self.retry_at: datetime | None = None

    async def request(self, path: str, params: Any = None) -> Any:
        if self.cooldown_store:
            saved = await self.cooldown_store.setting("hh_retry_until")
            if saved:
                self.retry_at = datetime.fromisoformat(saved)
        if self.retry_at and self.retry_at > datetime.now(UTC):
            raise ProviderCooldown(self.retry_at, "HeadHunter cooldown active")
        headers = {"User-Agent": self.settings.hh_user_agent}
        if self.settings.hh_access_token:
            headers["Authorization"] = f"Bearer {self.settings.hh_access_token.get_secret_value()}"
        for attempt in range(self.settings.http_attempts):
            await self.sleep(self.settings.hh_request_interval_seconds)
            try:
                response = await self.client.get(
                    f"https://api.hh.ru{path}",
                    params=params,
                    headers=headers,
                    timeout=self.settings.http_timeout_seconds,
                )
            except httpx.TransportError:
                if attempt + 1 == self.settings.http_attempts:
                    raise ProviderError("HeadHunter transport failure") from None
                await self.sleep(retry_delay(None, attempt))
                continue
            if response.status_code == 429 or response.status_code >= 500:
                delay = retry_delay(response.headers.get("Retry-After"), attempt)
                if response.status_code == 429 or response.headers.get("Retry-After"):
                    self.retry_at = datetime.now(UTC) + timedelta(seconds=delay)
                    if self.cooldown_store:
                        await self.cooldown_store.set_setting(
                            "hh_retry_until",
                            self.retry_at.isoformat(),
                        )
                    # Long cooldowns are durable, rather than blocking a collection indefinitely.
                    if delay > 60 or attempt + 1 == self.settings.http_attempts:
                        raise ProviderCooldown(self.retry_at, "HeadHunter cooldown active")
                if attempt + 1 == self.settings.http_attempts:
                    raise ProviderError(f"HeadHunter temporary HTTP {response.status_code}")
                log.warning("hh_retry status=%s attempt=%s", response.status_code, attempt + 1)
                await self.sleep(delay)
                continue
            if response.status_code in (404, 410):
                return None
            if response.is_error:
                # 403/CAPTCHA/auth errors are terminal: no circumvention or repeated attempts.
                raise ProviderError(f"HeadHunter HTTP {response.status_code}")
            try:
                return response.json()
            except ValueError:
                raise ProviderError("HeadHunter invalid JSON") from None
        raise ProviderError("HeadHunter attempts exhausted")

    async def load_areas(self) -> None:
        if self.kz_areas is not None:
            return
        tree = await self.request("/areas/159")
        ids: set[str] = set()

        def walk(node: Any) -> None:
            if not isinstance(node, dict) or not isinstance(node.get("id"), str):
                raise ProviderError("HeadHunter invalid area tree")
            ids.add(node["id"])
            children = node.get("areas", [])
            if not isinstance(children, list):
                raise ProviderError("HeadHunter invalid area children")
            for child in children:
                walk(child)

        walk(tree)
        self.kz_areas = ids

    def normalize(self, raw: dict[str, Any]) -> NormalizedVacancy:
        try:
            area, employer = raw.get("area") or {}, raw.get("employer") or {}
            salary = raw.get("salary") or {}
            experience = raw.get("experience") or {}
            formats = raw.get("work_format") or []
            format_names = [f["name"] for f in formats if f.get("name")]
            if not format_names and raw.get("schedule"):
                format_names = [raw["schedule"]["name"]]
            url = raw["alternate_url"]
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.hostname not in {
                "hh.ru",
                "hh.kz",
                "astana.hh.kz",
                "almaty.hh.kz",
                "hh.uz",
                "hh.kg",
                "hh.by",
                "rabota.by",
                "hh1.az",
                "headhunter.ge",
                "headhunter.kg",
            }:
                raise ValueError("Unexpected vacancy URL")
            return NormalizedVacancy(
                external_id=raw["id"],
                title=raw["name"],
                company=employer.get("name"),
                location=area.get("name"),
                country="Kazakhstan" if area.get("id") in (self.kz_areas or set()) else None,
                salary_from=salary.get("from"),
                salary_to=salary.get("to"),
                salary_currency=salary.get("currency"),
                salary_gross=salary.get("gross"),
                employment_format=", ".join(format_names) or None,
                experience_requirement=experience.get("name"),
                description=plain_text(raw.get("description")),
                skills=[s["name"] for s in raw.get("key_skills", [])],
                url=url,
                published_at=raw["published_at"],
                is_active=not raw.get("archived", False),
            )
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ProviderError("HeadHunter invalid vacancy response") from None

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        if not external_id.isdigit():
            raise ProviderError("Invalid HeadHunter vacancy ID")
        await self.load_areas()
        raw = await self.request(f"/vacancies/{external_id}")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ProviderError("HeadHunter detail must be an object")
        vacancy = self.normalize(raw)
        return vacancy if vacancy.is_active else None

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        await self.load_areas()
        since = datetime.now(UTC) - timedelta(days=self.settings.vacancy_max_age_days)
        seen: set[str] = set()
        for query in self.search.queries:
            for page in range(self.settings.hh_max_pages):
                params = [
                    ("text", query),
                    ("page", str(page)),
                    ("per_page", str(self.settings.hh_per_page)),
                    ("date_from", since.strftime("%Y-%m-%dT%H:%M:%S%z")),
                    ("order_by", "publication_time"),
                    *[("area", a) for a in self.search.areas],
                    *[("experience", e) for e in self.search.experience],
                ]
                try:
                    result = Page.model_validate(await self.request("/vacancies", params))
                except ValidationError:
                    raise ProviderError("HeadHunter invalid search page") from None
                if result.page != page:
                    raise ProviderError("HeadHunter unexpected page number")
                for item in result.items:
                    external_id = item.get("id")
                    if not isinstance(external_id, str) or not external_id.isdigit():
                        raise ProviderError("HeadHunter invalid search item ID")
                    if external_id in seen:
                        continue
                    seen.add(external_id)
                    vacancy = await self.refresh(external_id)
                    if vacancy and vacancy.published_at >= since:
                        yield vacancy
                if not result.items or page + 1 >= result.pages:
                    break
                if page + 1 == self.settings.hh_max_pages:
                    log.warning(
                        "hh_search_truncated query_index=%s", self.search.queries.index(query)
                    )
