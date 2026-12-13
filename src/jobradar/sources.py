"""Explicit source allowlists. No arbitrary crawling or guessed company boards."""

import json
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator

SLUG = r"^[A-Za-z0-9][A-Za-z0-9_-]*$"


def channel_name(value: str | int) -> str:
    value = str(value).strip()
    for prefix in ("https://web.telegram.org/k/#@", "https://t.me/", "http://t.me/", "@"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    value = value.rstrip("/").lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}|-100\d{5,18}", value):
        raise ValueError("Use a Telegram channel username or numeric -100... channel ID")
    if value.startswith("-") and int(value) >= -1_000_000_000_000:
        raise ValueError("Use a fully marked Telegram channel ID")
    return value


def _https_root(value: HttpUrl | None, *, allow_path: bool) -> HttpUrl | None:
    if value is None:
        return None
    parsed = urlsplit(str(value))
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port:
        raise ValueError("Source URLs must be plain HTTPS without credentials or ports")
    if not allow_path and parsed.path not in ("", "/"):
        raise ValueError("Use the site root, e.g. https://careers.example.com")
    return value


class CompanyBoard(BaseModel):
    """A single employer's official public job board, verified by its real identifier."""

    kind: Literal["greenhouse", "lever", "ashby", "smartrecruiters", "wordpress"]
    board: str = Field(min_length=1, max_length=28, pattern=SLUG)
    company: str = Field(min_length=1, max_length=200)
    # SmartRecruiters only: ISO 3166-1 alpha-2 filter, e.g. "kz", applied by the API.
    country: str | None = Field(default=None, pattern=r"^[a-z]{2}$")
    # WordPress only: careers site root and the public REST post type of vacancies.
    url: HttpUrl | None = None
    post_type: str | None = Field(default=None, max_length=40, pattern=SLUG)
    interval_hours: int = Field(default=3, ge=1, le=168)
    enabled: bool = True

    @model_validator(mode="after")
    def kind_options(self) -> "CompanyBoard":
        _https_root(self.url, allow_path=False)
        if self.kind == "wordpress":
            if self.url is None or self.post_type is None:
                raise ValueError("WordPress boards need url and post_type")
        elif self.url is not None or self.post_type is not None:
            raise ValueError("url/post_type apply only to WordPress boards")
        if self.country is not None and self.kind != "smartrecruiters":
            raise ValueError("country filter applies only to SmartRecruiters")
        return self

    @property
    def source(self) -> str:
        return f"{self.kind}:{self.board}"


class HimalayasSearch(BaseModel):
    q: str | None = Field(default=None, min_length=1, max_length=100)
    seniority: str | None = Field(default=None, max_length=100, pattern=r"^[A-Za-z, -]+$")
    employment_type: str | None = Field(default=None, max_length=100, pattern=r"^[A-Za-z, -]+$")


class HimalayasFeed(BaseModel):
    """Himalayas public API; country filter returns jobs open to residents of that country."""

    kind: Literal["himalayas"]
    country: str = Field(default="KZ", pattern=r"^[A-Z]{2}$")
    searches: list[HimalayasSearch] = Field(min_length=1, max_length=10)
    max_pages: int = Field(default=1, ge=1, le=3)
    interval_hours: int = Field(default=6, ge=6, le=168)
    enabled: bool = True

    @model_validator(mode="after")
    def request_cap(self) -> "HimalayasFeed":
        # Owner limit: at most 10 search requests per pass, at most every 6 hours.
        if len(self.searches) * self.max_pages > 10:
            raise ValueError("Himalayas: searches × max_pages must not exceed 10 requests")
        return self

    @property
    def source(self) -> str:
        return "himalayas"


class JobicyFeed(BaseModel):
    """Jobicy public API; terms ask for at most one synchronisation pass per hour."""

    kind: Literal["jobicy"]
    geo: str = Field(default="anywhere", pattern=r"^[a-z-]{2,40}$")
    industries: list[str] = Field(
        default_factory=lambda: ["engineering"], min_length=1, max_length=5
    )
    tag: str | None = Field(default=None, min_length=2, max_length=140)
    interval_hours: int = Field(default=6, ge=1, le=168)
    enabled: bool = True

    @field_validator("industries")
    @classmethod
    def slugs(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[a-z-]{2,40}", value) for value in values):
            raise ValueError("Jobicy industries must be slugs")
        return values

    @property
    def source(self) -> str:
        return "jobicy"


class RssFeed(BaseModel):
    """Public RSS 2.0 / Atom feeds explicitly configured by the owner."""

    kind: Literal["rss"]
    name: str = Field(min_length=2, max_length=30, pattern=r"^[a-z][a-z0-9_]*$")
    format: Literal["generic", "habr_career"] = "generic"
    urls: list[HttpUrl] = Field(min_length=1, max_length=10)
    company: str | None = Field(default=None, min_length=1, max_length=200)
    interval_hours: int = Field(default=3, ge=1, le=168)
    enabled: bool = True

    @field_validator("urls")
    @classmethod
    def https_urls(cls, values: list[HttpUrl]) -> list[HttpUrl]:
        for value in values:
            _https_root(value, allow_path=True)
        return values

    @property
    def source(self) -> str:
        return f"rss:{self.name}"


class YoungJuniorFeed(BaseModel):
    kind: Literal["youngjunior"]
    interval_hours: int = Field(default=12, ge=12, le=168)
    enabled: bool = True

    @property
    def source(self) -> str:
        return "youngjunior"


JobFeed = Annotated[
    HimalayasFeed | JobicyFeed | RssFeed | YoungJuniorFeed, Field(discriminator="kind")
]


class SourcesConfig(BaseModel):
    headhunter_enabled: bool = True
    telegram_channels: list[str] = Field(default_factory=list, max_length=100)
    company_boards: list[CompanyBoard] = Field(default_factory=list, max_length=100)
    job_feeds: list[JobFeed] = Field(default_factory=list, max_length=20)
    linkedin_search_enabled: bool = False
    linkedin_queries: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("telegram_channels")
    @classmethod
    def normalized_channels(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(channel_name(value) for value in values))

    @model_validator(mode="after")
    def unique_boards(self) -> "SourcesConfig":
        identities = {(board.kind, board.board) for board in self.company_boards}
        if len(identities) != len(self.company_boards):
            raise ValueError("Duplicate company boards")
        feeds = [feed.source for feed in self.job_feeds]
        if len(set(feeds)) != len(feeds):
            raise ValueError("Duplicate job feeds")
        return self


def load_sources(path: Path) -> SourcesConfig:
    return SourcesConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
