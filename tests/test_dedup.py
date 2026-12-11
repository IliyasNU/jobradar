"""Cross-source duplicates, hidden/saved vacancies and closure against real PostgreSQL."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from jobradar.collection import Collector
from jobradar.matching import Match
from jobradar.models import Notification, Vacancy, utcnow
from jobradar.providers.registry import ProviderRegistry
from jobradar.search import SearchConfig

pytestmark = pytest.mark.integration
MATCH = Match(score=80, reason="test", eligible=True)


def copy(vacancy, source, external_id, **update):
    return vacancy.model_copy(
        update={"source": source, "external_id": external_id, "company": "Example LLC", **update}
    )


async def test_upsert_reports_insert_duplicate_and_keeps_discovery_time(rig, vacancy):
    first = await rig.repo.upsert(copy(vacancy, "telegram", "-100:1"), MATCH)
    assert first.inserted and not first.duplicate
    async with rig.db.sessions() as session:
        discovered = (await session.get(Vacancy, first.id)).collected_at
    again = await rig.repo.upsert(copy(vacancy, "telegram", "-100:1"), MATCH)
    assert again.id == first.id and not again.inserted
    async with rig.db.sessions() as session:
        row = await session.get(Vacancy, first.id)
    assert row.collected_at == discovered  # Discovery date never moves on updates.
    assert row.source_rank == 2 and len(row.fingerprint) == 40
    other = await rig.repo.upsert(copy(vacancy, "greenhouse:example", "77"), MATCH)
    assert other.inserted and other.duplicate


async def test_listing_shows_best_source_once_and_links_the_rest(rig, vacancy):
    channel = await rig.repo.upsert(copy(vacancy, "telegram", "-100:1"), MATCH)
    feed = await rig.repo.upsert(copy(vacancy, "himalayas", "example/job"), MATCH)
    board = await rig.repo.upsert(copy(vacancy, "greenhouse:example", "77"), MATCH)
    unrelated = await rig.repo.upsert(
        copy(vacancy, "telegram", "-100:2", company="Other", title="Python Intern"), MATCH
    )
    rows, total = await rig.repo.listing(limit=10)
    assert total == 2 and {row.id for row in rows} == {board.id, unrelated.id}
    async with rig.db.sessions() as session:
        best = await session.get(Vacancy, board.id)
    also = await rig.repo.also_found(best)
    assert [row.id for row in also] == [feed.id, channel.id]
    # When the best copy closes, the next most authoritative one takes its place.
    await rig.repo.deactivate("greenhouse:example", "77")
    rows, _ = await rig.repo.listing(limit=10)
    assert {row.id for row in rows} == {feed.id, unrelated.id}


async def test_same_source_postings_with_same_title_are_not_merged(rig, vacancy):
    almaty = await rig.repo.upsert(
        copy(vacancy, "greenhouse:example", "1", location="Almaty"), MATCH
    )
    astana = await rig.repo.upsert(
        copy(vacancy, "greenhouse:example", "2", location="Astana"), MATCH
    )
    assert not astana.duplicate
    rows, total = await rig.repo.listing(limit=10)
    assert total == 2 and {row.id for row in rows} == {almaty.id, astana.id}


async def test_telegram_reposts_in_two_channels_are_one_posting(rig, vacancy):
    body = "Ищем Junior Python разработчика в Астане. FastAPI, PostgreSQL, Docker. " * 3
    first = await rig.repo.upsert(
        copy(vacancy, "telegram", "-100:1", company=None, description=body), MATCH
    )
    repost = await rig.repo.upsert(
        copy(vacancy, "telegram", "-200:9", company=None, description=body), MATCH
    )
    assert repost.duplicate
    rows, total = await rig.repo.listing(limit=10)
    assert total == 1 and rows[0].id == first.id


async def test_hidden_posting_disappears_with_all_its_copies(rig, vacancy):
    board = await rig.repo.upsert(copy(vacancy, "greenhouse:example", "77"), MATCH)
    await rig.repo.upsert(copy(vacancy, "telegram", "-100:1"), MATCH)
    await rig.repo.hide(board.id)
    assert (await rig.repo.listing(limit=10))[1] == 0
    assert await rig.repo.random() is None
    with pytest.raises(LookupError):
        await rig.repo.hide(999999)


async def test_saved_toggle_and_list(rig, vacancy):
    stored = await rig.repo.upsert(copy(vacancy, "greenhouse:example", "77"), MATCH)
    assert await rig.repo.toggle_saved(stored.id) is True
    assert await rig.repo.is_saved(stored.id)
    await rig.repo.deactivate("greenhouse:example", "77")
    saved = await rig.repo.saved()
    assert [row.id for row in saved] == [stored.id] and saved[0].is_active is False
    assert await rig.repo.toggle_saved(stored.id) is False
    assert await rig.repo.saved() == []


async def test_notified_posting_is_not_queued_again_via_another_source(rig, vacancy):
    feed = await rig.repo.upsert(copy(vacancy, "himalayas", "example/job"), MATCH)
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    now = utcnow()
    assert await rig.notifications.enqueue("slot-1", now) == 1
    # The company board copy arrives later and becomes the visible representative.
    await rig.repo.upsert(copy(vacancy, "greenhouse:example", "77"), MATCH)
    assert await rig.notifications.enqueue("slot-2", now) == 0
    async with rig.db.sessions() as session:
        queued = list(await session.scalars(select(Notification.vacancy_id)))
    assert queued == [feed.id]


async def test_deactivate_missing_closes_only_unseen_postings_of_that_source(rig, vacancy):
    for external_id in ("1", "2", "3"):
        await rig.repo.upsert(copy(vacancy, "greenhouse:example", external_id), MATCH)
    await rig.repo.upsert(copy(vacancy, "lever:other", "2", company="Other"), MATCH)
    assert await rig.repo.deactivate_missing("greenhouse:example", {"1", "3"}) == 1
    assert await rig.repo.deactivate_missing("greenhouse:example", set()) == 0
    async with rig.db.sessions() as session:
        active = {
            (row.source, row.external_id)
            for row in await session.scalars(select(Vacancy).where(Vacancy.is_active))
        }
    assert active == {
        ("greenhouse:example", "1"),
        ("greenhouse:example", "3"),
        ("lever:other", "2"),
    }


async def test_collector_counts_new_matching_per_source(rig, vacancy, tmp_path):
    path = tmp_path / "sources.json"
    path.write_text(
        json.dumps(
            {
                "headhunter_enabled": False,
                "company_boards": [{"kind": "greenhouse", "board": "example", "company": "Ex"}],
            }
        ),
        encoding="utf-8",
    )
    settings = rig.settings.model_copy(update={"sources_config": path})
    value = ProviderRegistry(None, settings, SearchConfig(), rig.repo)
    board = copy(vacancy, "greenhouse:example", "77")

    class Board:
        async def collect(self):
            yield board

    value.providers = {"greenhouse:example": Board()}
    result = await Collector(rig.repo, value, rig.matcher).run()
    assert result["new_matching"] == 1
    entry = (await value.health())["greenhouse:example"]
    assert entry["new"] == 1 and entry["new_matching"] == 1 and entry["stored"] == 1
    # A second run of the same data adds nothing new; forced runs ignore the interval.
    result = await Collector(rig.repo, value, rig.matcher).run(force=True)
    assert result["new_matching"] == 0
    assert (await value.health())["greenhouse:example"]["stored"] == 1


async def test_migration_backfilled_columns_exist(rig):
    async with rig.db.engine.connect() as connection:
        columns = {
            row[0]
            for row in await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'vacancies'"
                )
            )
        }
        indexes = {
            row[0]
            for row in await connection.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'vacancies'")
            )
        }
    assert {"fingerprint", "source_rank"} <= columns
    assert "ix_vacancies_fingerprint" in indexes


async def test_stale_duplicate_does_not_shadow_fresh_copy(rig, vacancy):
    old = copy(vacancy, "greenhouse:example", "77", published_at=utcnow() - timedelta(days=20))
    await rig.repo.upsert(old, MATCH)
    fresh = await rig.repo.upsert(copy(vacancy, "telegram", "-100:1"), MATCH)
    rows, total = await rig.repo.listing(limit=10)
    assert total == 1 and rows[0].id == fresh.id


async def test_migration_backfills_existing_rows(rig, migrated_database):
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

    await rig.db.engine.dispose()
    alembic("downgrade", "9b00d3a21f45")
    try:
        async with rig.db.engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO vacancies (source, external_id, title, company, url, "
                    "collected_at, updated_at, relevance_score, matching_reason, is_active, "
                    "skills) VALUES ('himalayas', 'a/b', 'Junior Python Engineer', 'Canonical', "
                    "'https://himalayas.app/x', now(), now(), 80, 'ok', true, '[]')"
                )
            )
        await rig.db.engine.dispose()
    finally:
        alembic("upgrade", "head")
    async with rig.db.engine.connect() as connection:
        row = (
            await connection.execute(text("SELECT fingerprint, source_rank FROM vacancies"))
        ).one()
    assert row.source_rank == 1 and len(row.fingerprint) == 40
