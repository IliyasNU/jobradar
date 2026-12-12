from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select, text

from jobradar.api import create_app
from jobradar.matching import Match
from jobradar.models import Notification, utcnow
from jobradar.preferences import CATEGORY_LABELS, VacancyFilters, vacancy_category
from jobradar.repository import Repository


@pytest.mark.parametrize(
    "title,category",
    [
        ("Junior Python Backend Developer", "backend"),
        ("ML Engineer Intern", "ml_ai"),
        ("Junior Data Scientist", "data_science"),
        ("Data Analyst Intern", "data_analyst"),
        ("Стажёр аналитик данных", "data_analyst"),
        ("Junior Data Engineer", "data_engineering"),
    ],
)
def test_category_assignment(title, category):
    assert vacancy_category(title) == category


@pytest.mark.parametrize(
    "values",
    [
        {"categories": []},
        {"categories": ["unknown"]},
        {"place": "us"},
        {"minimum_score": 54},
        {"minimum_score": 101},
        {"collector_budget": 10000},
    ],
)
def test_invalid_preferences_rejected(values):
    with pytest.raises(ValidationError):
        VacancyFilters(**values)


async def add_role(rig, vacancy, title, number, experience="Нет опыта", score=90):
    row = vacancy.model_copy(
        update={
            "title": title,
            "external_id": str(number),
            "company": f"Company {number}",
            "experience_requirement": experience,
        }
    )
    return await rig.repo.upsert(row, Match(score, "test", True))


async def test_filters_persist_and_run_before_pagination_without_affecting_collection(rig, vacancy):
    await add_role(rig, vacancy, "Junior Python Backend Developer", 1)
    await add_role(rig, vacancy, "Data Analyst Intern", 2)
    await add_role(rig, vacancy, "Junior Data Analyst", 3, "Required 1 year experience")
    await add_role(rig, vacancy, "ML Engineer Intern", 4)
    prefs = VacancyFilters(categories=["data_analyst"], no_experience=True)
    await rig.repo.set_preferences(prefs)
    restarted = Repository(rig.db, rig.settings)
    assert await restarted.preferences() == prefs
    rows, total = await restarted.listing(limit=1)
    assert total == 1 and rows[0].external_id == "2"
    rows, total = await restarted.listing(limit=1, offset=1)
    assert total == 1 and rows == []
    assert (await restarted.random()).external_id == "2"
    assert (await restarted.stats())["total_collected"] == 4


async def test_filtered_duplicate_does_not_shadow_eligible_copy(rig, vacancy):
    raw = vacancy.model_copy(
        update={
            "title": "Junior Python Backend Developer",
            "company": "Shared Employer",
            "source": "greenhouse:employer",
            "external_id": "1",
            "experience_requirement": "Required 1 year experience",
        }
    )
    await rig.repo.upsert(raw, Match(90, "test", True))
    copy = raw.model_copy(
        update={
            "source": "telegram",
            "external_id": "2",
            "experience_requirement": "Нет опыта",
        }
    )
    await rig.repo.upsert(copy, Match(90, "test", True))
    await rig.repo.set_preferences(VacancyFilters(no_experience=True))
    rows, count = await rig.repo.listing()
    assert count == 1 and rows[0].source == "telegram"


async def test_notification_filter_change_cancels_before_http_and_can_be_requeued(rig, vacancy):
    await rig.repo.upsert(vacancy, rig.matcher.evaluate(vacancy))
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    assert await rig.notifications.enqueue("filters-before", utcnow()) == 1
    rig.provider.refresh = AsyncMock(return_value=vacancy)
    await rig.repo.set_preferences(VacancyFilters(categories=["ml_ai"]))
    assert await rig.notifications.dispatch() == 0
    rig.provider.refresh.assert_not_awaited()
    rig.sender.send.assert_not_awaited()
    async with rig.db.sessions() as session:
        row = await session.scalar(select(Notification))
        assert row.status == "cancelled" and row.last_error == "filters_changed"
        assert row.attempts == 0
    await rig.repo.set_preferences(VacancyFilters(categories=["backend"]))
    assert await rig.notifications.enqueue("filters-after", utcnow()) == 1
    assert await rig.notifications.dispatch() == 1
    async with rig.db.sessions() as session:
        rows = list(await session.scalars(select(Notification)))
        assert len(rows) == 1 and rows[0].status == "sent"
        assert rows[0].slot_id == "filters-after"


async def test_changed_filters_during_refresh_prevent_send_without_deactivating_job(rig, vacancy):
    stored = await rig.repo.upsert(vacancy, rig.matcher.evaluate(vacancy))
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    await rig.notifications.enqueue("filters-inflight", utcnow())

    async def refresh(_):
        await rig.repo.set_preferences(VacancyFilters(categories=["data_analyst"]))
        return vacancy

    rig.provider.refresh = refresh
    assert await rig.notifications.dispatch() == 0
    rig.sender.send.assert_not_awaited()
    from jobradar.models import Vacancy

    async with rig.db.sessions() as session:
        notice = await session.scalar(select(Notification))
        job = await session.get(Vacancy, stored.id)
        assert notice.status == "cancelled" and notice.last_error == "filters_changed"
        assert notice.attempts == 0 and job.is_active


async def test_preferences_api_auth_validation_and_budget_invariance(rig):
    budget = {"requests": ["2026-12-11T00:00:00Z"], "next_collection_at": "2026-12-12T00:00:00Z"}
    await rig.repo.set_setting("brave_request_budget", budget)
    rig.provider.collect = AsyncMock(side_effect=AssertionError("No collection from filters"))
    rig.provider.refresh = AsyncMock(side_effect=AssertionError("No refresh from filters"))
    app = create_app(rig.settings, rig)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/api/v1/preferences")).status_code == 401
        assert (await client.put("/api/v1/preferences", json={})).status_code == 401
        headers = {"X-Admin-API-Key": rig.settings.admin_api_key.get_secret_value()}
        result = await client.get("/api/v1/preferences", headers=headers)
        assert set(result.json()["categories"]) == set(CATEGORY_LABELS)
        assert (
            await client.put("/api/v1/preferences", json={"categories": []}, headers=headers)
        ).status_code == 422
        desired = VacancyFilters(categories=["data_analyst"], no_experience=True).model_dump()
        saved = await client.put("/api/v1/preferences", json=desired, headers=headers)
        assert saved.status_code == 200 and saved.json() == desired
        assert (await client.get("/api/v1/cards", headers=headers)).status_code == 200
    assert await rig.repo.setting("brave_request_budget") == budget
    rig.provider.collect.assert_not_awaited()
    rig.provider.refresh.assert_not_awaited()


async def test_filter_migration_backfills_existing_rows_and_preserves_budget(
    rig, migrated_database
):
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).parents[1]
    env = {
        **os.environ,
        "DATABASE_URL": migrated_database,
        "ADMIN_API_KEY": "migration-test-key-0000000000000000",
    }

    def alembic(*args):
        subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=root,
            env=env,
            check=True,
            capture_output=True,
        )

    budget = {"requests": ["2026-12-11T00:00:00Z"]}
    await rig.repo.set_setting("brave_request_budget", budget)
    await rig.db.engine.dispose()
    alembic("downgrade", "c4e2a9f1b7d3")
    try:
        async with rig.db.engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO vacancies (source,external_id,title,company,url,collected_at,"
                    "updated_at,relevance_score,matching_reason,is_active,skills,"
                    "experience_requirement) VALUES ('telegram','old','Data Analyst Intern',"
                    "'Employer','https://t.me/example/1',now(),now(),80,'old',true,'[]',"
                    + "'Нет опыта')"
                )
            )
        await rig.db.engine.dispose()
    finally:
        alembic("upgrade", "head")
    async with rig.db.engine.connect() as connection:
        row = (
            await connection.execute(
                text("SELECT category,no_work_experience,matching_reason FROM vacancies")
            )
        ).one()
    assert row.category == "data_analyst" and row.no_work_experience
    assert row.matching_reason == "old"
    assert await rig.repo.setting("brave_request_budget") == budget
    await rig.db.engine.dispose()
    alembic("downgrade", "c4e2a9f1b7d3")
    try:
        assert await rig.repo.setting("brave_request_budget") == budget
    finally:
        await rig.db.engine.dispose()
        alembic("upgrade", "head")
