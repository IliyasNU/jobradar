"""Explicit source allowlists. No arbitrary crawling or guessed company boards."""

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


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


class CompanyBoard(BaseModel):
    kind: Literal["greenhouse", "lever", "ashby"]
    board: str = Field(min_length=1, max_length=28, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    company: str = Field(min_length=1, max_length=200)


class SourcesConfig(BaseModel):
    headhunter_enabled: bool = True
    telegram_channels: list[str] = Field(default_factory=list, max_length=100)
    company_boards: list[CompanyBoard] = Field(default_factory=list, max_length=100)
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
        return self


def load_sources(path: Path) -> SourcesConfig:
    return SourcesConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
