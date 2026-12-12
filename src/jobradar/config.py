from functools import lru_cache
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from aiogram.utils.token import TokenValidationError, validate_token
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_QUERIES = [
    "Python Backend",
    "Junior Python Developer",
    "Python Developer Intern",
    "Backend Developer Junior",
    "Software Engineer Intern",
    "Junior Software Engineer",
    "FastAPI Developer",
    "Junior Full Stack Python",
    "AI Engineer Intern",
    "ML Engineer Intern",
    "Data Engineer Junior",
    "Python стажер",
    "Python стажёр",
    "Python начинающий",
    "Backend стажировка",
    "Младший разработчик Python",
    "Data Science Intern",
    "Junior Data Scientist",
    "Machine Learning Intern",
    "AI Research Intern",
    "NLP Intern",
    "Computer Vision Intern",
    "Стажер Data Science",
    "Младший исследователь данных",
    "Стажер машинное обучение",
    "Data Analyst Intern",
    "Junior Data Analyst",
    "Entry-level Data Analyst",
    "Стажер аналитик данных",
    "Аналитик данных без опыта",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    database_url: SecretStr
    admin_api_key: SecretStr = Field(min_length=32)
    bot_token: SecretStr | None = None
    admin_telegram_id: int = Field(default=0, ge=0)
    timezone: str = "Asia/Almaty"
    collection_interval_minutes: int = Field(default=60, ge=5, le=1440)
    vacancy_max_age_days: int = Field(default=7, ge=1, le=30)
    min_relevance_score: int = Field(default=70, ge=0, le=100)
    storage_min_score: int = Field(default=55, ge=0, le=100)
    notification_times: str = "12:00,18:00,21:00"
    max_notifications_per_run: int = Field(default=3, ge=1, le=10)
    notifications_enabled: bool = True
    latest_count: int = Field(default=5, ge=1, le=10)
    log_level: str = "INFO"
    search_config: Path = Path("config/search.json")
    sources_config: Path = Path("config/sources.json")
    telegram_api_id: int | None = Field(default=None, gt=0)
    telegram_api_hash: SecretStr | None = None
    telegram_session: SecretStr | None = None
    brave_search_api_key: SecretStr | None = None
    brave_request_limit: int = Field(default=800, ge=1, le=800)
    brave_collection_interval_hours: int = Field(default=24, ge=24, le=168)
    brave_search_max_pages: int = Field(default=1, ge=1, le=3)
    hh_user_agent: str = "JobRadar/0.1 (personal vacancy discovery)"
    # Neutral identifier for company/aggregator APIs; HH keeps its own contact agent.
    source_user_agent: str = Field(
        default="JobRadar/0.2 (personal job alerts)", min_length=3, max_length=200
    )
    source_timeout_seconds: int = Field(default=300, ge=30, le=1800)
    source_max_response_bytes: int = Field(default=8_000_000, ge=100_000, le=32_000_000)
    hh_access_token: SecretStr | None = None
    hh_per_page: int = Field(default=50, ge=1, le=100)
    hh_max_pages: int = Field(default=10, ge=1, le=20)
    http_timeout_seconds: float = Field(default=20, ge=1, le=120)
    http_attempts: int = Field(default=4, ge=1, le=6)
    hh_request_interval_seconds: float = Field(default=0.5, ge=0.1, le=60)
    outbox_max_attempts: int = Field(default=5, ge=1, le=10)
    outbox_max_age_hours: int = Field(default=24, ge=1, le=72)
    worker_health_max_age_seconds: int = Field(default=300, ge=60)
    # Address of the web version in the owner's browser (SSH tunnel by default).
    web_url: str = Field(
        default="http://127.0.0.1:8089",
        max_length=200,
        pattern=r"^https?://[A-Za-z0-9.\-\[\]:]+(?:/[A-Za-z0-9._~\-/]*)?$",
    )
    salary_minimum: Annotated[int | None, Field(ge=0)] = None
    salary_currency: str | None = None

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("database_url")
    @classmethod
    def postgres_only(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use postgresql+asyncpg://")
        if "replace_with" in value.get_secret_value():
            raise ValueError("Replace the DATABASE_URL placeholder")
        return value

    @field_validator("admin_api_key")
    @classmethod
    def real_api_key(cls, value: SecretStr) -> SecretStr:
        if value.get_secret_value().startswith(("replace_with", "your_")):
            raise ValueError("Generate an ADMIN_API_KEY instead of using a placeholder")
        return value

    @field_validator("bot_token")
    @classmethod
    def valid_bot_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            try:
                validate_token(value.get_secret_value())
            except TokenValidationError:
                raise ValueError("BOT_TOKEN has an invalid format") from None
        return value

    @field_validator("notification_times")
    @classmethod
    def valid_times(cls, value: str) -> str:
        import re

        times = value.split(",")
        if not times or len(times) != len(set(times)):
            raise ValueError("Notification times must be nonempty and unique")
        if any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in times):
            raise ValueError("Use comma-separated HH:MM times")
        return value

    @model_validator(mode="after")
    def paired_salary(self) -> "Settings":
        if self.salary_minimum is not None and not self.salary_currency:
            raise ValueError("SALARY_CURRENCY is required with SALARY_MINIMUM")
        return self

    def require_telegram(self) -> None:
        if self.bot_token is None or self.admin_telegram_id <= 0:
            raise ValueError("Worker requires BOT_TOKEN and positive ADMIN_TELEGRAM_ID")


@lru_cache
def get_settings() -> Settings:
    return Settings()
