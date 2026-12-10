import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import text

from jobradar.collection import Collector
from jobradar.config import Settings
from jobradar.db import Database
from jobradar.matching import Matcher
from jobradar.models import utcnow
from jobradar.notifications import NotificationService
from jobradar.repository import Repository
from jobradar.schemas import NormalizedVacancy
from jobradar.search import SearchConfig

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch):
    original = httpx.AsyncClient.send

    async def guarded(client, request, *args, **kwargs):
        if not isinstance(client._transport, httpx.MockTransport | httpx.ASGITransport):
            raise AssertionError("External HTTP is forbidden during tests")
        return await original(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded)


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://jobradar@127.0.0.1:55432/jobradar_test",
        admin_api_key="test-api-key-0000000000000000000000",
        admin_telegram_id=123456,
        search_config=ROOT / "config/search.json",
    )


@pytest.fixture
def vacancy():
    return NormalizedVacancy(
        external_id="1001",
        title="Junior Python Backend Developer",
        company="Test Company",
        location="Astana",
        country="Kazakhstan",
        experience_requirement="Нет опыта",
        description=(
            "Develop REST APIs with Python, FastAPI, PostgreSQL, SQLAlchemy and Docker. "
            "Mentorship for junior engineers. Git and CI/CD. " * 3
        ),
        skills=["Python", "FastAPI", "PostgreSQL", "SQLAlchemy", "Docker", "Git"],
        url="https://hh.kz/vacancy/1001",
        published_at=utcnow(),
    )


@pytest.fixture(scope="session")
def migrated_database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database ending in _test")
    if not url.split("?")[0].endswith("_test"):
        pytest.fail("Refusing to truncate a database whose name does not end in _test")
    env = {
        **os.environ,
        "DATABASE_URL": url,
        "ADMIN_API_KEY": "migration-test-key-0000000000000000",
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
    )
    return url


@pytest.fixture
async def rig(settings, vacancy, migrated_database):
    settings = settings.model_copy(
        update={"database_url": type(settings.database_url)(migrated_database)}
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE notification_history, notification_slots, vacancy_views, "
                "vacancies, application_settings, collection_runs RESTART IDENTITY CASCADE"
            )
        )
    repo = Repository(db, settings)
    matcher = Matcher(settings, SearchConfig())

    class Provider:
        async def collect(self):
            yield vacancy

        async def refresh(self, external_id):
            return vacancy.model_copy(update={"external_id": external_id})

    provider = Provider()
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    collector = Collector(repo, provider, matcher)
    notifications = NotificationService(repo, collector, provider, matcher, sender)
    value = SimpleNamespace(
        settings=settings,
        db=db,
        repo=repo,
        matcher=matcher,
        provider=provider,
        sender=sender,
        collector=collector,
        notifications=notifications,
    )
    yield value
    await db.close()
