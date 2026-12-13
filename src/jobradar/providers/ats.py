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
from jobradar.providers.hh import CooldownStore, ProviderError, plain_text
from jobradar.providers.http import SourceHttp
from jobradar.schemas import NormalizedVacancy

log = logging.getLogger(__name__)
KINDS = {"greenhouse", "lever", "ashby", "smartrecruiters", "wordpress"}
KZ_WORDS = re.compile(r"kazakhstan|казахстан|astana|астана|almaty|алматы", re.I)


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
    # A successful board listing is the complete set of open postings for this board.
    complete_snapshot = True
    truncated = False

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
        country: str | None = None,
        url: str | None = None,
        post_type: str | None = None,
    ):
        if kind not in KINDS:
            raise ValueError("Unsupported company job-board kind")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", board) or len(f"{kind}:{board}") > 40:
            raise ValueError("Board must be a safe slug and source ID must fit 40 characters")
        if not company.strip() or len(company) > 1000:
            raise ValueError("Company name must contain 1–1000 characters")
        if country is not None and not re.fullmatch(r"[a-z]{2}", country):
            raise ValueError("Country filter must be an ISO alpha-2 code")
        self.client, self.settings, self.kind, self.board = client, settings, kind, board
        self.company, self.source, self.sleep = company, f"{kind}:{board}", sleep
        self.cooldown_store, self.country = cooldown_store, country
        self.host: str | None = None
        if kind == "wordpress":
            parsed = urlsplit(url or "")
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.port
                or parsed.path not in ("", "/")
                or not post_type
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", post_type)
            ):
                raise ValueError("WordPress boards need an HTTPS site root and a post type slug")
            self.host = parsed.hostname
            root = f"https://{parsed.hostname}/wp-json/wp/v2/{post_type}"
        self.endpoint = {
            "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
            "lever": f"https://api.lever.co/v0/postings/{board}",
            "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{board}",
            "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{board}/postings",
            "wordpress": root if kind == "wordpress" else "",
        }[kind]
        self.http = SourceHttp(
            client,
            settings,
            self.source,
            "Company API",
            sleep=self._sleep,
            cooldown_store=cooldown_store,
            interval_seconds=settings.hh_request_interval_seconds,
        )

    async def _sleep(self, seconds: float) -> None:
        # Indirection keeps tests able to replace .sleep after construction.
        await self.sleep(seconds)

    @property
    def retry_at(self) -> datetime | None:
        return self.http.retry_at

    async def request(
        self,
        external_id: str | None = None,
        *,
        params: dict | None = None,
        missing_ok: bool = False,
    ) -> Any:
        url = self.endpoint + (f"/{identifier(external_id)}" if external_id else "")
        return await self.http.get_json(url, params=params, missing_ok=missing_ok)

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
            elif self.kind == "ashby":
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
            elif self.kind == "smartrecruiters":
                external_id, values = self._smartrecruiters(raw)
            else:
                external_id, values = self._wordpress(raw)
            return NormalizedVacancy(
                source=self.source,
                external_id=external_id,
                company=self.company,
                **values,
            )
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ProviderError("Company API invalid posting response") from None

    def _smartrecruiters(self, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        external_id = identifier(raw["id"])
        place = raw.get("location") or {}
        formats = [
            name for flag, name in (("remote", "Remote"), ("hybrid", "Hybrid")) if place.get(flag)
        ]
        employment = (raw.get("typeOfEmployment") or {}).get("label")
        if employment:
            formats.append(employment)
        sections = ((raw.get("jobAd") or {}).get("sections")) or {}
        parts = []
        # Company marketing text is omitted: it describes the employer, not the role.
        for key in ("jobDescription", "qualifications", "additionalInformation"):
            section = sections.get(key) or {}
            if section.get("text"):
                parts.append(f"{section.get('title') or ''}\n{section['text']}")
        city = ", ".join(v for v in (place.get("city"), country_name(place.get("country"))) if v)
        url = (
            raw.get("postingUrl") or f"https://jobs.smartrecruiters.com/{self.board}/{external_id}"
        )
        if urlsplit(application_url(url)).hostname != "jobs.smartrecruiters.com":
            raise ValueError("Unexpected SmartRecruiters posting host")
        return external_id, {
            "title": raw["name"],
            "country": country_name(place.get("country")),
            "location": place.get("fullLocation") or city or None,
            "employment_format": ", ".join(formats) or None,
            "experience_requirement": (raw.get("experienceLevel") or {}).get("label"),
            "description": clean_text("\n".join(parts)) if parts else None,
            "url": url,
            # releasedDate is the posting's publication on the employer's job board.
            "published_at": raw.get("releasedDate"),
            "is_active": raw.get("active", True) is not False,
        }

    def _wordpress(self, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        external_id = identifier(raw["id"])
        title = clean_text((raw.get("title") or {}).get("rendered"))
        if not title:
            raise ValueError("Missing title")
        url = application_url(raw["link"])
        if urlsplit(url).hostname != self.host:
            raise ValueError("Posting link must stay on the configured careers site")
        # Careers sites such as inDrive append the hiring country to the title.
        parts = re.split(r"\s+[–—-]\s+", title)
        suffix = parts[-1].strip() if len(parts) > 1 and len(parts[-1]) <= 40 else None
        published = raw.get("date_gmt")
        if not isinstance(published, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", published
        ):
            raise ValueError("WordPress date_gmt must be a GMT timestamp")
        return external_id, {
            "title": title,
            "country": "Kazakhstan" if suffix and KZ_WORDS.search(suffix) else None,
            "location": suffix,
            "description": clean_text((raw.get("content") or {}).get("rendered")),
            "url": url,
            "published_at": f"{published}+00:00",
        }

    async def postings(self) -> AsyncIterator[dict[str, Any]]:
        if self.kind == "smartrecruiters":
            async for raw in self._smartrecruiters_postings():
                yield raw
            return
        if self.kind == "wordpress":
            async for raw in self._wordpress_postings():
                yield raw
            return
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
        self.truncated = True
        log.warning("company_board_truncated source=%s", self.source)

    async def _smartrecruiters_postings(self) -> AsyncIterator[dict[str, Any]]:
        limit, offset, details = 100, 0, 0
        for _ in range(10):
            params: dict[str, Any] = {"limit": limit, "offset": offset}
            if self.country:
                params["country"] = self.country
            result = await self.request(params=params)
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("content"), list)
                or not isinstance(result.get("totalFound"), int)
            ):
                raise ProviderError("Company API invalid board response")
            for item in result["content"]:
                if not isinstance(item, dict):
                    raise ProviderError("Company API invalid posting object")
                # Old summaries still count towards the full snapshot, but the registry
                # discards them by date. Save the detail budget for fresh postings.
                if item.get("name") and item.get("releasedDate"):
                    try:
                        published = datetime.fromisoformat(item["releasedDate"])
                    except (ValueError, TypeError):
                        published = None
                    if (
                        published
                        and published.tzinfo
                        and published
                        < datetime.now(UTC) - timedelta(days=self.settings.vacancy_max_age_days)
                    ):
                        yield item
                        continue
                if details >= 60:
                    self.truncated = True
                    log.warning("company_board_details_truncated source=%s", self.source)
                    return
                # The listing has no description; one bounded detail request per posting.
                detail = await self.request(identifier(item.get("id")), missing_ok=True)
                details += 1
                if detail is None:
                    continue
                if not isinstance(detail, dict):
                    raise ProviderError("Company API invalid posting object")
                yield detail
            offset += len(result["content"])
            if not result["content"] or offset >= result["totalFound"]:
                return
        self.truncated = True
        log.warning("company_board_truncated source=%s", self.source)

    async def _wordpress_postings(self) -> AsyncIterator[dict[str, Any]]:
        since = datetime.now(UTC) - timedelta(days=self.settings.vacancy_max_age_days)
        for page in range(1, 6):
            response = await self.http.get(
                self.endpoint,
                params={
                    "per_page": 100,
                    "page": page,
                    "after": since.strftime("%Y-%m-%dT%H:%M:%S"),
                    "orderby": "date",
                    "order": "desc",
                    "_fields": "id,date_gmt,link,title,content",
                },
            )
            result = response.json()
            if not isinstance(result, list) or any(not isinstance(raw, dict) for raw in result):
                raise ProviderError("Company API invalid board response")
            for raw in result:
                yield raw
            pages = response.headers.get("X-WP-TotalPages", "1")
            if not pages.isdigit() or page >= int(pages):
                return
        self.truncated = True
        log.warning("company_board_truncated source=%s", self.source)

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        # Set by a capped listing; a partial listing must never close unseen postings.
        self.truncated = False
        seen: set[str] = set()
        total = invalid = 0
        async for raw in self.postings():
            total += 1
            try:
                vacancy = self.normalize(raw)
            except ProviderError:
                # Skip it, but an incomplete snapshot must never close unseen postings.
                invalid += 1
                self.truncated = True
                log.warning("company_posting_invalid source=%s", self.source)
                continue
            if vacancy.external_id not in seen:
                seen.add(vacancy.external_id)
                yield vacancy
        if invalid and invalid == total:
            raise ProviderError("Company API invalid posting response")

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        try:
            external_id = identifier(external_id)
        except ValueError:
            raise ProviderError("Invalid company posting ID") from None
        if self.kind in {"greenhouse", "lever", "smartrecruiters", "wordpress"}:
            params = {
                "lever": {"mode": "json"},
                "wordpress": {"_fields": "id,date_gmt,link,title,content"},
            }.get(self.kind)
            raw = await self.request(external_id, params=params, missing_ok=True)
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
            return vacancy if vacancy.is_active else None
        async for vacancy in self.collect():
            if vacancy.external_id == external_id:
                return vacancy
        return None
