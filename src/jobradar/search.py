import json

from pydantic import BaseModel, Field, model_validator

from jobradar.config import DEFAULT_QUERIES, Settings


class SearchConfig(BaseModel):
    queries: list[str] = Field(default_factory=lambda: DEFAULT_QUERIES.copy(), min_length=1)
    areas: list[str] = Field(default_factory=lambda: ["159"], min_length=1)
    experience: list[str] = Field(default_factory=lambda: ["noExperience", "between1And3"])
    weights: dict[str, int] = Field(
        default_factory=lambda: {
            "role": 35,
            "stack": 25,
            "experience": 20,
            "location": 15,
            "other": 5,
        }
    )

    @model_validator(mode="after")
    def valid_weights(self) -> "SearchConfig":
        expected = {"role", "stack", "experience", "location", "other"}
        if set(self.weights) != expected or sum(self.weights.values()) != 100:
            raise ValueError("Scoring weights must have the five components and total 100")
        if any(v < 0 for v in self.weights.values()):
            raise ValueError("Weights cannot be negative")
        if any(not q.strip() for q in self.queries) or any(not a.isdigit() for a in self.areas):
            raise ValueError("Queries must be nonempty and area IDs numeric")
        return self


def load_search(settings: Settings) -> SearchConfig:
    # A missing explicitly configured file is a startup error, never silent broad search.
    return SearchConfig.model_validate(
        json.loads(settings.search_config.read_text(encoding="utf-8"))
    )
