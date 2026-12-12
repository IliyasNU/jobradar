"""Public job aggregators and feeds: Himalayas API, Jobicy API, RSS/Atom.

Each adapter keeps the aggregator as the visible source and its own job URL, as their
terms require. Only fields that the source actually returns are stored; an update or
index timestamp never becomes a publication date.
"""

import asyncio
import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from jobradar.config import Settings
from jobradar.providers.hh import CooldownStore, ProviderError, plain_text
from jobradar.providers.http import SourceHttp
from jobradar.quality import detect_location
from jobradar.schemas import NormalizedVacancy
from jobradar.sources import HimalayasFeed, JobicyFeed, RssFeed

log = logging.getLogger(__name__)
SAFE_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,100}")


class ItemGuard:
    """Skip malformed items one by one; fail only when a whole response is unusable."""

    def __init__(self, source: str):
        self.source, self.total, self.invalid = source, 0, 0

    def normalize(self, convert, raw):
        self.total += 1
        try:
            return convert(raw)
        except ProviderError:
            self.invalid += 1
            log.warning("feed_item_invalid source=%s", self.source)
            return None

    def check(self, message: str) -> None:
        if self.invalid and self.invalid == self.total:
            raise ProviderError(message)


class StoredCopy:
    """Refresh result meaning: the source cannot re-check this item; keep the stored copy."""


STORED = StoredCopy()


def text_of(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return plain_text(unescape(value))


def https_url(value: Any, hosts: set[str] | None = None) -> str:
    if not isinstance(value, str):
        raise ValueError("Missing URL")
    parsed = urlsplit(value.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("URL must be HTTPS without credentials")
    if hosts is not None and parsed.hostname not in hosts:
        raise ValueError("Unexpected URL host")
    return value.strip()


def salary_note(minimum: Any, maximum: Any, currency: Any, period: Any) -> str | None:
    values = [str(v) for v in (minimum, maximum) if isinstance(v, int | float) and v > 0]
    if not values:
        return None
    unit = period if isinstance(period, str) and period else "period unspecified"
    code = currency if isinstance(currency, str) else ""
    return f"Salary ({unit}): {' – '.join(values)} {code}".strip()


class HimalayasProvider:
    source = "himalayas"
    complete_snapshot = False
    # A forced collection never shortens the configured 6-hour interval.
    strict_interval = True
    BASE = "https://himalayas.app/jobs/api"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        feed: HimalayasFeed,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
    ):
        self.settings, self.feed = settings, feed
        # Keyless requests share a public allowance: stay slow and sequential.
        self.http = SourceHttp(
            client,
            settings,
            self.source,
            "Himalayas API",
            sleep=sleep,
            cooldown_store=cooldown_store,
            interval_seconds=2.0,
        )

    @staticmethod
    def job_id(guid: Any) -> str:
        url = https_url(guid, {"himalayas.app"})
        path = urlsplit(url).path
        match = re.fullmatch(r"/companies/([a-z0-9-]{1,60})/jobs/([a-z0-9-]{1,120})/?", path)
        if not match:
            raise ValueError("Unexpected Himalayas job identifier")
        external_id = f"{match.group(1)}/{match.group(2)}"
        if len(external_id) > 100:
            raise ValueError("Himalayas identifier too long")
        return external_id

    def normalize(self, raw: dict[str, Any]) -> NormalizedVacancy | None:
        try:
            external_id = self.job_id(raw["guid"])
            restrictions = raw.get("locationRestrictions") or []
            if not isinstance(restrictions, list) or any(
                not isinstance(v, str) for v in restrictions
            ):
                raise ValueError("Invalid location restrictions")
            country = self.feed.country
            names = {"KZ": "Kazakhstan"}
            if restrictions and names.get(country, country) not in restrictions:
                return None  # Not open to residents of the configured country.
            expiry = raw.get("expiryDate")
            if isinstance(expiry, int | float) and expiry < datetime.now(UTC).timestamp():
                return None
            if not restrictions:
                location, place = "Remote, worldwide", None
            else:
                shown = (
                    ", ".join(restrictions)
                    if len(restrictions) <= 5
                    else f"{len(restrictions)} countries incl. Kazakhstan"
                )
                location, place = f"Remote ({shown})", "Kazakhstan"
            seniority = raw.get("seniority") or []
            employment = raw.get("employmentType")
            description = text_of(raw.get("description")) or text_of(raw.get("excerpt"))
            note = salary_note(
                raw.get("minSalary"),
                raw.get("maxSalary"),
                raw.get("currency"),
                raw.get("salaryPeriod"),
            )
            if note:
                description = f"{description or ''}\n{note}".strip()
            return NormalizedVacancy(
                source=self.source,
                external_id=external_id,
                title=text_of(raw["title"]) or "",
                company=text_of(raw.get("companyName")),
                location=location,
                country=place,
                employment_format=", ".join(v for v in ("Remote", employment) if v),
                experience_requirement=", ".join(v for v in seniority if isinstance(v, str))
                or None,
                description=description,
                # Terms require applicationLink for every apply action.
                url=https_url(raw["applicationLink"], {"himalayas.app"}),
                # pubDate is documented as the last update time, not publication.
                published_at=None,
            )
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ProviderError("Himalayas invalid job response") from None

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        seen: set[str] = set()
        guard = ItemGuard(self.source)
        for search in self.feed.searches:
            params = {
                "country": self.feed.country,
                "sort": "recent",
                **search.model_dump(exclude_none=True),
            }
            for page in range(1, self.feed.max_pages + 1):
                result = await self.http.get_json(
                    f"{self.BASE}/search", params={**params, "page": page}
                )
                jobs = result.get("jobs") if isinstance(result, dict) else None
                if not isinstance(jobs, list) or any(not isinstance(j, dict) for j in jobs):
                    raise ProviderError("Himalayas invalid search response")
                for raw in jobs:
                    vacancy = guard.normalize(self.normalize, raw)
                    if vacancy and vacancy.external_id not in seen:
                        seen.add(vacancy.external_id)
                        yield vacancy
                if len(jobs) < 20:
                    break
        guard.check("Himalayas invalid job response")

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        match = re.fullmatch(r"([a-z0-9-]{1,60})/([a-z0-9-]{1,120})", external_id)
        if not match:
            raise ProviderError("Invalid Himalayas job identifier")
        company, slug = match.groups()
        result = await self.http.get_json(
            f"{self.BASE}/companies/{company}/jobs/{slug}", missing_ok=True
        )
        if result is None:
            return None  # 404 not found or 410 closed.
        job = result.get("job") if isinstance(result, dict) else None
        if not isinstance(job, dict):
            raise ProviderError("Himalayas invalid job response")
        return self.normalize(job)


class JobicyProvider:
    source = "jobicy"
    complete_snapshot = False
    # Jobicy terms: at most one synchronisation per hour, even for manual runs.
    strict_interval = True
    BASE = "https://jobicy.com/api/jobs"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        feed: JobicyFeed,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
    ):
        self.settings, self.feed = settings, feed
        self.http = SourceHttp(
            client,
            settings,
            self.source,
            "Jobicy API",
            sleep=sleep,
            cooldown_store=cooldown_store,
            interval_seconds=1.0,
        )

    def normalize(self, raw: dict[str, Any]) -> NormalizedVacancy:
        try:
            if isinstance(raw["id"], bool) or not isinstance(raw["id"], int):
                raise ValueError("Invalid Jobicy ID")
            geo = text_of(raw.get("jobGeo")) or ""
            worldwide = geo.strip().lower() in {"anywhere", "worldwide"}
            types = raw.get("jobType") or []
            types = types if isinstance(types, list) else [types]
            description = text_of(raw.get("jobDescription")) or text_of(raw.get("jobExcerpt"))
            note = salary_note(
                raw.get("salaryMin"),
                raw.get("salaryMax"),
                raw.get("salaryCurrency"),
                raw.get("salaryPeriod"),
            )
            if note:
                description = f"{description or ''}\n{note}".strip()
            level = raw.get("jobLevel")
            return NormalizedVacancy(
                source=self.source,
                external_id=str(raw["id"]),
                title=text_of(raw["jobTitle"]) or "",
                company=text_of(raw.get("companyName")),
                location="Remote, worldwide (anywhere)" if worldwide else (geo or None),
                employment_format=", ".join(["Remote", *(t for t in types if isinstance(t, str))]),
                experience_requirement=level if isinstance(level, str) and level != "Any" else None,
                description=description,
                url=https_url(raw["url"], {"jobicy.com"}),
                # Jobicy documents pubDate as the ISO publication date-time.
                published_at=raw.get("pubDate"),
            )
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ProviderError("Jobicy invalid job response") from None

    async def _page(self, params: dict[str, Any]) -> dict[str, Any]:
        result = await self.http.get_json(self.BASE, params=params)
        if not isinstance(result, dict):
            raise ProviderError("Jobicy invalid response")
        return result

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        params: dict[str, Any] = {
            "count": 100,
            "geo": self.feed.geo,
            "industry": ",".join(self.feed.industries),
        }
        if self.feed.tag:
            params["tag"] = self.feed.tag
        seen: set[str] = set()
        guard = ItemGuard(self.source)
        for _ in range(3):
            result = await self._page(params)
            jobs = result.get("jobs")
            if not isinstance(jobs, list) or any(not isinstance(j, dict) for j in jobs):
                raise ProviderError("Jobicy invalid response")
            for raw in jobs:
                vacancy = guard.normalize(self.normalize, raw)
                if vacancy and vacancy.external_id not in seen:
                    seen.add(vacancy.external_id)
                    yield vacancy
            cursor = result.get("nextCursor")
            if not result.get("hasMore") or not isinstance(cursor, str) or not cursor:
                break
            params = {**params, "cursor": cursor}
        guard.check("Jobicy invalid job response")

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        if not re.fullmatch(r"[1-9]\d{0,15}", external_id):
            raise ProviderError("Invalid Jobicy job identifier")
        result = await self.http.get_json(self.BASE, params={"jobId": external_id}, missing_ok=True)
        if result is None or result.get("success") is False:
            return None
        jobs = result.get("jobs")
        if not isinstance(jobs, list):
            raise ProviderError("Jobicy invalid response")
        for raw in jobs:
            if isinstance(raw, dict) and str(raw.get("id")) == external_id:
                return self.normalize(raw)
        return None


# --- RSS / Atom ---------------------------------------------------------------------

ATOM = "{http://www.w3.org/2005/Atom}"
CURRENCIES = {"₽": "RUR", "₸": "KZT", "$": "USD", "€": "EUR", "₴": "UAH"}


def parse_feed(body: bytes) -> list[dict[str, str | None]]:
    head = body[:2048].lower()
    if b"<!doctype" in head or b"<!entity" in body.lower():
        # Feeds never need DTDs; refusing them rules out entity expansion attacks.
        raise ProviderError("Feed contains a DTD; refused")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise ProviderError("Feed is not well-formed XML") from None
    items: list[dict[str, str | None]] = []
    if root.tag == "rss":
        for item in root.iterfind("./channel/item"):
            items.append(
                {
                    "title": item.findtext("title"),
                    "link": item.findtext("link"),
                    "guid": item.findtext("guid"),
                    "published": item.findtext("pubDate"),
                    "description": item.findtext("description"),
                    "author": item.findtext("author"),
                }
            )
    elif root.tag == f"{ATOM}feed":
        for entry in root.iterfind(f"{ATOM}entry"):
            link = next(
                (
                    node.get("href")
                    for node in entry.iterfind(f"{ATOM}link")
                    if node.get("rel") in (None, "alternate")
                ),
                None,
            )
            items.append(
                {
                    "title": entry.findtext(f"{ATOM}title"),
                    "link": link,
                    "guid": entry.findtext(f"{ATOM}id"),
                    # Atom <updated> is an edit time and never substitutes publication.
                    "published": entry.findtext(f"{ATOM}published"),
                    "description": entry.findtext(f"{ATOM}content")
                    or entry.findtext(f"{ATOM}summary"),
                    "author": entry.findtext(f"{ATOM}author/{ATOM}name"),
                }
            )
    else:
        raise ProviderError("Unsupported feed format")
    return items[:500]


def feed_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = (
            datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if re.match(r"\d{4}-\d{2}-\d{2}", value.strip())
            else parsedate_to_datetime(value)
        )
    except (TypeError, ValueError, IndexError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


HABR_LEVELS = {"intern", "junior", "middle", "senior", "lead"}
# "Алматы (Казахстан)" or, with a former name, "Астана (Нур-Султан) (Казахстан)".
HABR_PLACE = r"([^,()]+?(?: \([^()]+\))?) \(([^()]+)\)"
SALARY_PART = r"\b{word} ((?:\d[\d ]*)\d) ?([₽₸$€₴])"


def parse_habr(item: dict[str, str | None]) -> dict[str, Any] | None:
    """Habr Career RSS item: «Требуется «Role» (City, salary)» plus a sentence summary.

    The summary reads: «Компания «X» ищет … на вакансию «Role». City (Country), …. От N ₽
    до M ₽. Полный рабочий день. Можно удалённо. Требуемые навыки: #junior, #Python.»
    """
    title = (item.get("title") or "").strip()
    role = re.search(r"«(.+)»", title)
    if not role:
        return None
    summary = (item.get("description") or "").strip()
    # Everything before the closing quote of the role belongs to the free-text role name.
    rest = re.split(r"»\.\s*", summary, maxsplit=1)[-1]
    sentences = [part.strip() for part in re.split(r"\.\s+", rest) if part.strip()]
    places: list[tuple[str, str]] = []
    if sentences and re.fullmatch(rf"(?:{HABR_PLACE}(?:, )?)+", sentences[0]):
        places = re.findall(HABR_PLACE, sentences.pop(0))
    values: dict[str, Any] = {
        "title": role.group(1).strip(),
        "company": (item.get("author") or "").strip() or None,
        "location": "; ".join(f"{city.strip()}, {country}" for city, country in places) or None,
        "country": "Kazakhstan"
        if any(country.lower() == "казахстан" for _, country in places)
        else None,
        "employment_format": "Можно удалённо" if "Можно удалённо" in sentences else None,
    }
    for sentence in sentences:
        low = re.search(SALARY_PART.format(word="[Оо]т"), sentence)
        high = re.search(SALARY_PART.format(word="[Дд]о"), sentence)
        if sentence[:2].lower() in {"от", "до"} and (low or high):
            values.update(
                salary_from=Decimal(low.group(1).replace(" ", "")) if low else None,
                salary_to=Decimal(high.group(1).replace(" ", "")) if high else None,
                salary_currency=CURRENCIES.get((low or high).group(2)),
            )
            break
    # Skill names may contain '#' themselves (C#), so split the tag list on commas.
    listed = re.search(r"Требуемые навыки:\s*(.+?)\.?$", summary)
    tags = [
        tag.strip().removeprefix("#")
        for tag in (listed.group(1).split(",") if listed else [])
        if tag.strip().startswith("#")
    ]
    level = next((tag for tag in tags if tag.lower() in HABR_LEVELS), None)
    values["experience_requirement"] = level.capitalize() if level else None
    values["skills"] = [tag for tag in tags if tag != level][:20]
    return values


class RssProvider:
    complete_snapshot = False

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        feed: RssFeed,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
    ):
        self.settings, self.feed, self.source = settings, feed, feed.source
        self.http = SourceHttp(
            client,
            settings,
            self.source,
            "Feed",
            sleep=sleep,
            cooldown_store=cooldown_store,
            interval_seconds=2.0,
        )

    def normalize(self, item: dict[str, str | None]) -> NormalizedVacancy | None:
        try:
            link = https_url(item.get("link"))
            guid = (item.get("guid") or link).strip()
            external_id = (
                guid if SAFE_ID.fullmatch(guid) else hashlib.sha256(guid.encode()).hexdigest()[:40]
            )
            published = feed_date(item.get("published"))
            if self.feed.format == "habr_career":
                values = parse_habr(item)
                if values is None:
                    return None
                description = text_of(item.get("description"))
            else:
                title = text_of(item.get("title"))
                if not title:
                    return None
                description = text_of(item.get("description"))
                location, country = detect_location(f"{title}\n{description or ''}")
                values = {
                    "title": title,
                    "company": self.feed.company,
                    "location": location,
                    "country": country,
                }
            return NormalizedVacancy(
                source=self.source,
                external_id=external_id,
                description=description,
                url=link,
                published_at=published,
                **values,
            )
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ProviderError("Feed invalid item") from None

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        seen: set[str] = set()
        guard = ItemGuard(self.source)
        for url in self.feed.urls:
            result = await self.http.get(
                str(url),
                accept="application/rss+xml, application/atom+xml, application/xml",
                conditional=True,
            )
            if result is None or result.status == 304:
                continue  # Unchanged since the last poll: nothing new to parse.
            for item in parse_feed(result.body):
                vacancy = guard.normalize(self.normalize, item)
                if vacancy and vacancy.external_id not in seen:
                    seen.add(vacancy.external_id)
                    yield vacancy
        guard.check("Feed invalid item")

    async def refresh(self, external_id: str) -> NormalizedVacancy | StoredCopy | None:
        if self.feed.format == "habr_career" and re.fullmatch(r"[1-9]\d{0,15}", external_id):
            # robots.txt permits /vacancies/<id>; a 404/410 there proves removal.
            page = await self.http.get(
                f"https://career.habr.com/vacancies/{external_id}",
                accept="text/html",
                missing_ok=True,
            )
            if page is None:
                return None
        # A feed only lists recent items; absence is not proof that a job closed.
        return STORED
