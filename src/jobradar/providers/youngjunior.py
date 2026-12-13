"""Two public city pages and bounded JobPosting reads. No private or search APIs."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from html.parser import HTMLParser

import httpx

from jobradar.config import Settings
from jobradar.providers.feeds import ItemGuard, text_of
from jobradar.providers.hh import CooldownStore, ProviderError
from jobradar.providers.http import SourceHttp
from jobradar.schemas import NormalizedVacancy
from jobradar.sources import YoungJuniorFeed

HOME = "https://youngjunior.ru"
CITIES = {"astana": ("астана", "astana"), "almaty": ("алматы", "almaty")}
JOB_PATH = re.compile(r"/[a-z][a-z0-9-]{0,39}/jobs/([1-9][0-9]{0,15})")
TARGET = re.compile(
    r"\b(?:python|back[ -]?end|full[ -]?stack|software|data|ai|ml|bi|nlp|llm|"
    r"machine learning|computer vision)\b|б[еэ]кенд|данны[хм]|машинн\w+ обучен",
    re.I,
)
SENIOR = re.compile(r"\b(?:senior|lead|principal|staff)\b|старш|ведущ|руководител", re.I)


class PublicPage(HTMLParser):
    def __init__(self, body: bytes):
        super().__init__()
        self.links: dict[str, str] = {}
        self.jobs: list[dict] = []
        self.path = None
        self.ld = False
        self.feed(body.decode("utf-8", errors="replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a":
            path = attributes.get("href") or ""
            if JOB_PATH.fullmatch(path):
                self.path = path
                self.links[path] = ""
        elif tag == "script":
            self.ld = attributes.get("type") == "application/ld+json"

    def handle_endtag(self, tag):
        if tag == "a":
            self.path = None
        elif tag == "script":
            self.ld = False

    def handle_data(self, data):
        if self.ld:
            try:
                record = json.loads(data)
            except (ValueError, RecursionError):
                return
            if isinstance(record, dict) and record.get("@type") == "JobPosting":
                self.jobs.append(record)
        elif self.path:
            self.links[self.path] += " " + data


class YoungJuniorProvider:
    source = "youngjunior"
    strict_interval = True
    complete_snapshot = False
    per_city = 6

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        feed: YoungJuniorFeed,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
    ):
        self.http = SourceHttp(
            client,
            settings,
            self.source,
            "Young&Junior",
            sleep=sleep,
            cooldown_store=cooldown_store,
            interval_seconds=2.0,
        )

    def normalize(self, item: tuple[str, bytes]) -> NormalizedVacancy | None:
        path, body = item
        try:
            (job,) = PublicPage(body).jobs
            match = JOB_PATH.fullmatch(path)
            if not match or str(job["identifier"]["value"]) != match[1]:
                raise ValueError
            if job.get("validThrough"):
                if datetime.fromisoformat(job["validThrough"]) <= datetime.now(UTC):
                    return None
            # The site uses a default country even for Astana. Require the posting's
            # own locality and the city listing to agree before accepting it.
            city = job["jobLocation"]["address"]["addressLocality"].strip().lower()
            if not any(city in names for names in CITIES.values()):
                return None
            months = (job.get("experienceRequirements") or {}).get("monthsOfExperience")
            employment = job.get("employmentType")
            experience = None
            if type(months) is int and months >= 0:
                if months >= 36:
                    return None
                experience = f"{months} months" if months else "No experience required"
            elif employment == "INTERN":
                experience = "Internship"
            return NormalizedVacancy(
                source=self.source,
                external_id=path,
                url=HOME + path,
                title=text_of(job["title"]),
                description=text_of(job.get("description")),
                company=text_of((job.get("hiringOrganization") or {}).get("name")),
                country="Kazakhstan",
                location=city.title(),
                published_at=datetime.fromisoformat(job["datePosted"]),
                experience_requirement=experience,
                employment_format=employment,
            )
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ProviderError("Young&Junior invalid JobPosting") from None

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        seen: set[str] = set()
        guard = ItemGuard(self.source)
        for city, names in CITIES.items():
            listing = await self.http.get(f"{HOME}/location/{city}", accept="text/html")
            if not listing or not (links := PublicPage(listing.body).links):
                raise ProviderError("Young&Junior missing city listings")
            fetched = 0
            for path, label in links.items():
                if path in seen or not TARGET.search(label) or SENIOR.search(label):
                    continue
                detail = await self.http.get(HOME + path, accept="text/html", missing_ok=True)
                if detail:
                    vacancy = guard.normalize(self.normalize, (path, detail.body))
                    if vacancy and vacancy.location.lower() in names:
                        seen.add(path)
                        yield vacancy
                fetched += 1
                if fetched >= self.per_city:
                    break
        guard.check("Young&Junior invalid JobPosting")

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        if not JOB_PATH.fullmatch(external_id):
            raise ProviderError("Young&Junior invalid identifier")
        detail = await self.http.get(HOME + external_id, accept="text/html", missing_ok=True)
        return self.normalize((external_id, detail.body)) if detail else None
