"""Persisted owner filters. Filtering never initiates source requests."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jobradar.roles import is_ai_data_role, is_data_analyst_role

Category = Literal["backend", "ml_ai", "data_science", "data_analyst", "data_engineering"]
FilterPlace = Literal["astana", "almaty", "kz", "remote"]
CATEGORY_LABELS = {
    "backend": "Python / Backend",
    "ml_ai": "ML / AI",
    "data_science": "Data Science",
    "data_analyst": "Data Analyst",
    "data_engineering": "Data Engineering",
}
FILTERS_KEY = "vacancy_filters"


class VacancyFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    categories: list[Category] = Field(
        default_factory=lambda: list(CATEGORY_LABELS), min_length=1, max_length=5
    )
    place: FilterPlace | None = None
    no_experience: bool = False
    minimum_score: int = Field(default=70, ge=55, le=100)

    @field_validator("categories")
    @classmethod
    def distinct_categories(cls, value: list[Category]) -> list[Category]:
        return list(dict.fromkeys(value))


def vacancy_category(title: str) -> Category:
    if is_data_analyst_role(title):
        return "data_analyst"
    if re.search(
        r"\bdata scien(?:ce|tist)\b|(?:исследоват\w*|анализ) данных|дата.?са[йи]ентист",
        title,
        re.I,
    ):
        return "data_science"
    if re.search(r"\b(?:data|analytics) engineer\b|инженер (?:по )?данны", title, re.I):
        return "data_engineering"
    if is_ai_data_role(title):
        return "ml_ai"
    return "backend"
