"""Read-only integrations with official, public company job-board APIs."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from pydantic import ValidationError

from jobradar.config import Settings
from jobradar.providers.hh import (
    CooldownStore,
    ProviderCooldown,
    ProviderError,
    plain_text,
    retry_delay,
)
from jobradar.schemas import NormalizedVacancy

log = logging.getLogger(__name__)
KINDS = {"greenhouse", "lever", "ashby"}


def clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Description must be text")
    for _ in range(2):
        value = unescape(value)
    return plain_text(value)


def identifier(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError("Invalid posting ID")
    result = str(value)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", result):
        raise ValueError("Invalid posting ID")
    return result


def country_name(value: Any) -> str | None:
    if not value:
        return None
    if not isinstance(value, str):
        raise ValueError("Country must be text")
    return "Kazakhstan" if value.lower() in {"kz", "kaz", "kazakhstan", "казахстан"} else value


def application_url(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Missing application URL")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Application URL must be HTTPS without embedded credentials")
    # Only displayed to the user. This URL is never fetched by JobRadar.
    return value


class ATSProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        kind: str,
        board: str,
        company: str,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
    ):
        if kind not in KINDS:
            raise ValueError("Unsupported company job-board kind")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", board) or len(f"{kind}:{board}") > 40:
            raise ValueError("Board must be a safe slug and source ID must fit 40 characters")
        if not company.strip() or len(company) > 1000:
            raise ValueError("Company name must contain 1–1000 characters")
        self.client, self.settings, self.kind, self.board = client, settings, kind, board
        self.company, self.source, self.sleep = company, f"{kind}:{board}", sleep
        self.cooldown_store, self.retry_at = cooldown_store, None
        self.endpoint = {
            "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
            "lever": f"https://api.lever.co/v0/postings/{board}",
            "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{board}",
        }[kind]

    async def request(
        self,
        external_id: str | None = None,
        *,
        params: dict | None = None,
        missing_ok: bool = False,
    ) -> Any:
        key = f"provider_retry_until:{self.source}"
        if self.cooldown_store:
            saved = await self.cooldown_store.setting(key)
            if saved:
                self.retry_at = datetime.fromisoformat(saved)
        if self.retry_at and self.retry_at > datetime.now(UTC):
            raise ProviderCooldown(self.retry_at)
        url = self.endpoint + (f"/{identifier(external_id)}" if external_id else "")
        for attempt in range(self.settings.http_attempts):
            await self.sleep(self.settings.hh_request_interval_seconds)
            try:
                response = await self.client.get(
                    url,
                    params=params,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": self.settings.hh_user_agent,
                    },
                    timeout=self.settings.http_timeout_seconds,
                    follow_redirects=False,
                )
            except httpx.TransportError:
                if attempt + 1 >= self.settings.http_attempts:
                    raise ProviderError("Company API transport failure") from None
                await self.sleep(retry_delay(None, attempt))
                continue
            if response.status_code == 429 or response.status_code >= 500:
                delay = retry_delay(response.headers.get("Retry-After"), attempt)
                if response.status_code == 429 or response.headers.get("Retry-After"):
                    self.retry_at = datetime.now(UTC) + timedelta(seconds=delay)
                    if self.cooldown_store:
                        await self.cooldown_store.set_setting(key, self.retry_at.isoformat())
                    if delay > 60 or attempt + 1 >= self.settings.http_attempts:
                        raise ProviderCooldown(self.retry_at)
                if attempt + 1 >= self.settings.http_attempts:
                    raise ProviderError(f"Company API temporary HTTP {response.status_code}")
                log.warning(
                    "company_api_retry source=%s status=%s", self.source, response.status_code
                )
                await self.sleep(delay)
                continue
            if missing_ok and response.status_code in (404, 410):
                return None
            if not 200 <= response.status_code < 300:
                raise ProviderError(f"Company API HTTP {response.status_code}")
            try:
                return response.json()
            except ValueError:
                raise ProviderError("Company API returned invalid JSON") from None
        raise ProviderError("Company API attempts exhausted")

    def normalize(self, raw: dict[str, Any]) -> NormalizedVacancy:
        try:
            if self.kind == "greenhouse":
                external_id = identifier(raw["id"])
                location = (raw.get("location") or {}).get("name")
                description = clean_text(raw.get("content"))
                values = {
                    "title": raw["title"],
                    "location": location,
                    "description": description,
                    "url": application_url(raw["absolute_url"]),
                    # updated_at is an edit timestamp and cannot prove publication freshness.
                    "published_at": raw.get("first_published"),
                }
            elif self.kind == "lever":
                external_id = identifier(raw["id"])
                categories = raw.get("categories") or {}
                locations = categories.get("allLocations") or [categories.get("location")]
                if not isinstance(locations, list) or any(
                    not isinstance(v, str) for v in locations if v is not None
                ):
                    raise ValueError("Invalid locations")
                sections = [raw.get("descriptionPlain") or raw.get("description")]
                for section in raw.get("lists") or []:
                    sections.append(f"{section.get('text', '')}: {section.get('content', '')}")
                sections.append(raw.get("additionalPlain") or raw.get("additional"))
                salary = raw.get("salaryRange")
                if isinstance(salary, dict) and (
                    salary.get("min") is not None or salary.get("max") is not None
                ):
                    amount = " – ".join(
                        str(salary[k]) for k in ("min", "max") if salary.get(k) is not None
                    )
                    sections.append(
                        f"Salary range ({salary.get('interval') or 'period unspecified'}): "
                        f"{amount} {salary.get('currency') or ''}"
                    )
                values = {
                    "title": raw["text"],
                    "country": country_name(raw.get("country")),
                    "location": "; ".join(dict.fromkeys(v for v in locations if v)) or None,
                    "description": clean_text("\n".join(s for s in sections if s)),
                    "url": application_url(raw["hostedUrl"]),
                    "published_at": None,
                    "employment_format": ", ".join(
                        v
                        for v in (
                            raw.get("workplaceType"),
                            categories.get("commitment"),
                        )
                        if v
                    )
                    or None,
                }
            else:
                url = application_url(raw["jobUrl"])
                external_id = identifier(
                    raw.get("id") or unquote(urlsplit(url).path.rstrip("/").split("/")[-1])
                )
                postal = (raw.get("address") or {}).get("postalAddress") or {}
                locations = [raw.get("location")]
                for extra in raw.get("secondaryLocations") or []:
                    address = extra.get("address") or {}
                    locations.append(
                        ", ".join(
                            v
                            for v in (
                                extra.get("location"),
                                country_name(address.get("addressCountry")),
                            )
                            if v
                        )
                    )
                description = raw.get("descriptionPlain") or raw.get("descriptionHtml")
                compensation = raw.get("compensation") or {}
                if compensation.get("compensationTierSummary"):
                    description = (
                        (description or "") + "\n" + compensation["compensationTierSummary"]
                    )
                values = {
                    "title": raw["title"],
                    "country": country_name(postal.get("addressCountry")),
                    "location": "; ".join(dict.fromkeys(v for v in locations if v)) or None,
                    "description": clean_text(description),
                    "url": url,
                    "published_at": raw.get("publishedAt"),
                    "employment_format": ", ".join(
                        v
                        for v in (
                            raw.get("workplaceType"),
                            raw.get("employmentType"),
                        )
                        if v
                    )
                    or None,
                }
            return NormalizedVacancy(
                source=self.source,
                external_id=external_id,
                company=self.company,
                **values,
            )
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ProviderError("Company API invalid posting response") from None

    async def postings(self) -> AsyncIterator[dict[str, Any]]:
        if self.kind in {"greenhouse", "ashby"}:
            params = (
                {"content": "true"}
                if self.kind == "greenhouse"
                else {
                    "includeCompensation": "true",
                }
            )
            result = await self.request(params=params)
            if not isinstance(result, dict) or not isinstance(result.get("jobs"), list):
                raise ProviderError("Company API invalid board response")
            for raw in result["jobs"]:
                if not isinstance(raw, dict):
                    raise ProviderError("Company API invalid posting object")
                if self.kind == "ashby" and raw.get("isListed") is False:
                    continue
                # Greenhouse prospect posts are talent pools, not actual open vacancies.
                if (
                    self.kind == "greenhouse"
                    and "internal_job_id" in raw
                    and raw["internal_job_id"] is None
                ):
                    continue
                yield raw
            return
        limit = 100
        for page in range(100):
            result = await self.request(
                params={"mode": "json", "skip": page * limit, "limit": limit}
            )
            if not isinstance(result, list) or any(not isinstance(raw, dict) for raw in result):
                raise ProviderError("Lever invalid board response")
            for raw in result:
                yield raw
            if len(result) < limit:
                return
        log.warning("company_board_truncated source=%s", self.source)

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        seen: set[str] = set()
        async for raw in self.postings():
            vacancy = self.normalize(raw)
            if vacancy.external_id not in seen:
                seen.add(vacancy.external_id)
                yield vacancy

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        try:
            external_id = identifier(external_id)
        except ValueError:
            raise ProviderError("Invalid company posting ID") from None
        if self.kind in {"greenhouse", "lever"}:
            raw = await self.request(
                external_id,
                params={"mode": "json"} if self.kind == "lever" else None,
                missing_ok=True,
            )
            if raw is None:
                return None
            if not isinstance(raw, dict):
                raise ProviderError("Company API invalid posting object")
            if (
                self.kind == "greenhouse"
                and "internal_job_id" in raw
                and raw["internal_job_id"] is None
            ):
                return None
            vacancy = self.normalize(raw)
            if vacancy.external_id != external_id:
                raise ProviderError("Company API posting ID mismatch")
            return vacancy
        async for vacancy in self.collect():
            if vacancy.external_id == external_id:
                return vacancy
        return None
