from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


class NormalizedVacancy(BaseModel):
    source: str = "hh"
    external_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=1000)
    company: str | None = Field(default=None, max_length=1000)
    location: str | None = Field(default=None, max_length=1000)
    country: str | None = Field(default=None, max_length=100)
    salary_from: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=2)
    salary_to: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=2)
    salary_currency: str | None = Field(default=None, max_length=20)
    salary_gross: bool | None = None
    employment_format: str | None = Field(default=None, max_length=500)
    experience_requirement: str | None = Field(default=None, max_length=500)
    description: str | None = None
    skills: list[str] = Field(default_factory=list)
    url: HttpUrl
    published_at: datetime | None = None
    is_active: bool = True

    @field_validator("published_at")
    @classmethod
    def aware_time(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Publication timestamp must include a timezone")
        return value


class VacancyOut(NormalizedVacancy):
    model_config = ConfigDict(from_attributes=True)
    id: int
    relevance_score: int
    matching_reason: str
    collected_at: datetime
    updated_at: datetime


class VacancyPage(BaseModel):
    total: int
    items: list[VacancyOut]
    limit: int
    offset: int
