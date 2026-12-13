import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from jobradar.collection import Collector
from jobradar.matching import Match
from jobradar.models import Vacancy, utcnow
from jobradar.providers.hh import ProviderCooldown, ProviderError
from jobradar.providers.registry import ProviderRegistry
from jobradar.search import SearchConfig
from jobradar.sources import CompanyBoard, SourcesConfig, channel_name


class FakeRepository:
    def __init__(self):
        self.saved = {}
        self.upsert = AsyncMock()
        self.deactivate = AsyncMock()
        self.deactivate_missing = AsyncMock(return_value=0)

    async def setting(self, key, default=None):
        return self.saved.get(key, default)

    async def set_setting(self, key, value):
        # Model persisted serialization, not a reference to the caller's mutable dictionary.
        self.saved[key] = json.loads(json.dumps(value))


class FakeProvider:
    def __init__(self, rows=(), error=None):
        self.rows, self.error = list(rows), error
        self.refresh = AsyncMock(return_value=self.rows[0] if self.rows else None)

    async def collect(self):
        for row in self.rows:
            yield row
        if self.error:
            raise self.error


def registry(settings, tmp_path, config=None, repo=None):
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(config or {"headhunter_enabled": False}), encoding="utf-8")
    settings = settings.model_copy(update={"sources_config": path})
    return ProviderRegistry(None, settings, SearchConfig(), repo or FakeRepository())


@pytest.mark.parametrize(
    "value,expected",
    [
        ("@WorkItKZ", "workitkz"),
        ("https://t.me/WorkItKZ/", "workitkz"),
        ("http://t.me/WorkItKZ", "workitkz"),
        ("https://web.telegram.org/k/#@WorkItKZ", "workitkz"),
        (-1001234567890, "-1001234567890"),
    ],
)
def test_channel_normalization(value, expected):
    assert channel_name(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://example.org/jobs",
        "https://t.me/jobs/123",
        "https://t.me/+privateinvite",
        "../jobs",
        "@abc",
        "@abcd",
        "user name",
        "123456",
        "-123456",
    ],
)
def test_invalid_channel_reference_rejected(value):
    with pytest.raises(ValueError):
        channel_name(value)


def test_source_config_dedup_and_duplicate_board_validation():
    config = SourcesConfig(telegram_channels=["@WorkItKZ", "https://t.me/workitkz"])
    assert config.telegram_channels == ["workitkz"]
    with pytest.raises(ValidationError, match="Duplicate company boards"):
        SourcesConfig(
            company_boards=[
                {"kind": "lever", "board": "example", "company": "Example"},
                {"kind": "lever", "board": "example", "company": "Example Duplicate"},
            ]
        )


@pytest.mark.parametrize("board", ["../secret", "https://example.org", "example/jobs", "x" * 40])
def test_company_board_is_slug_not_fetch_url(board):
    with pytest.raises(ValidationError):
        CompanyBoard(kind="greenhouse", board=board, company="Example")


async def test_partial_collection_isolates_failed_source(settings, vacancy, tmp_path):
    value = registry(
        settings,
        tmp_path,
        {
            "headhunter_enabled": True,
            "company_boards": [{"kind": "greenhouse", "board": "example", "company": "Example"}],
        },
    )
    good = vacancy.model_copy(update={"source": "greenhouse:example", "external_id": "2001"})
    value.providers = {
        "hh": FakeProvider(error=ProviderError("unavailable")),
        "greenhouse:example": FakeProvider([good]),
    }
    assert [row async for row in value.collect()] == [good]
    saved = await value.repo.setting("source_results")
    assert saved["hh"] == {
        "status": "failed",
        "collected": 0,
        "error_type": "ProviderError",
        "detail": "unavailable",
    }
    assert saved["greenhouse:example"]["status"] == "ok"
    assert saved["greenhouse:example"]["collected"] == 1


async def test_one_source_can_yield_before_failure_without_losing_later_sources(
    settings, vacancy, tmp_path
):
    value = registry(
        settings,
        tmp_path,
        {
            "headhunter_enabled": True,
            "company_boards": [{"kind": "ashby", "board": "example", "company": "Example"}],
        },
    )
    other = vacancy.model_copy(update={"source": "ashby:example", "external_id": "2002"})
    value.providers = {
        "hh": FakeProvider([vacancy], RuntimeError("provider interrupted")),
        "ashby:example": FakeProvider([other]),
    }
    assert [row.external_id async for row in value.collect()] == [vacancy.external_id, "2002"]
    assert value.last_results["hh"]["status"] == "failed"
    assert value.last_results["hh"]["collected"] == 1
    assert value.last_results["ashby:example"]["status"] == "ok"


async def test_all_sources_failed_is_not_success(settings, tmp_path):
    value = registry(settings, tmp_path, {"headhunter_enabled": True})
    value.providers = {"hh": FakeProvider(error=ProviderError("unavailable"))}
    with pytest.raises(ProviderError, match="No configured"):
        _ = [row async for row in value.collect()]
    assert (await value.repo.setting("source_results"))["hh"]["status"] == "failed"


async def test_age_filter_uses_real_dates_and_accepts_explicitly_unknown_dates(
    settings, vacancy, tmp_path
):
    value = registry(settings, tmp_path, {"headhunter_enabled": True})
    old = vacancy.model_copy(
        update={"external_id": "old", "published_at": utcnow() - timedelta(days=10)}
    )
    undated = vacancy.model_copy(update={"external_id": "undated", "published_at": None})
    value.providers = {"hh": FakeProvider([vacancy, old, undated])}
    assert [row.external_id async for row in value.collect()] == [vacancy.external_id, "undated"]


async def test_optional_sources_without_credentials_are_reported_without_claiming_collection(
    settings, tmp_path
):
    value = registry(
        settings,
        tmp_path,
        {
            "headhunter_enabled": False,
            "linkedin_search_enabled": True,
            "telegram_channels": ["workitkz"],
            "linkedin_queries": ["Python Kazakhstan"],
        },
    )
    await value.reload()
    assert value.providers == {}
    status = await value.status()
    assert status["headhunter"]["enabled"] is False
    assert status["telegram"]["account_reader_configured"] is False
    assert "membership" in status["telegram"]["bot_channel_posts"]
    assert status["linkedin"]["enabled"] is True
    assert status["linkedin"]["search_key_configured"] is False
    assert "not verified" in status["linkedin"]["mode"]
    assert status["last_collection"] == {}


async def test_optional_sources_reload_uses_explicit_credentials_and_allowlist(
    settings, tmp_path, monkeypatch
):
    value = registry(
        settings,
        tmp_path,
        {
            "headhunter_enabled": False,
            "linkedin_search_enabled": True,
            "telegram_channels": ["@WorkItKZ"],
            "linkedin_queries": ["Python Kazakhstan"],
        },
    )
    value.settings.telegram_api_id = 123456
    value.settings.telegram_api_hash = SecretStr("test-api-hash")
    value.settings.telegram_session = SecretStr("test-user-session")
    value.settings.brave_search_api_key = SecretStr("test-search-key")
    telegram = Mock(return_value=FakeProvider())
    linkedin = Mock(return_value=FakeProvider())
    monkeypatch.setattr("jobradar.providers.telegram_channels.TelegramChannelProvider", telegram)
    monkeypatch.setattr("jobradar.providers.linkedin_search.LinkedInSearchProvider", linkedin)
    await value.reload()
    assert set(value.providers) == {"telegram", "linkedin_search"}
    assert telegram.call_args.args[1] == ["workitkz"]
    assert linkedin.call_args.args[2] == ["Python Kazakhstan"]
    serialized_status = json.dumps(await value.status())
    assert "test-api-hash" not in serialized_status and "test-search-key" not in serialized_status


async def test_channel_add_remove_persists_across_registry_restart(settings, tmp_path):
    repo = FakeRepository()
    value = registry(settings, tmp_path, {"telegram_channels": ["workitkz"]}, repo=repo)
    assert await value.change_channel("https://t.me/Python_Jobs") == ["workitkz", "python_jobs"]
    assert await value.change_channel("@PYTHON_JOBS") == ["workitkz", "python_jobs"]
    restarted = ProviderRegistry(None, value.settings, SearchConfig(), repo)
    assert await restarted.channels() == ["workitkz", "python_jobs"]
    assert await restarted.change_channel("workitkz", remove=True) == ["python_jobs"]
    assert await restarted.change_channel("python_jobs", remove=True) == []
    assert await value.channels() == []  # Persisted empty allowlist overrides file defaults.


async def test_source_aware_refresh_keeps_overlapping_external_ids_separate(
    settings, vacancy, tmp_path
):
    value = registry(
        settings,
        tmp_path,
        {
            "headhunter_enabled": True,
            "company_boards": [{"kind": "lever", "board": "example", "company": "Example"}],
        },
    )
    company_job = vacancy.model_copy(update={"source": "lever:example"})
    hh, company = FakeProvider([vacancy]), FakeProvider([company_job])
    value.providers = {"hh": hh, "lever:example": company}
    assert (
        await value.refresh_vacancy(
            SimpleNamespace(source="lever:example", external_id=vacancy.external_id)
        )
        == company_job
    )
    company.refresh.assert_awaited_once_with(vacancy.external_id)
    hh.refresh.assert_not_awaited()


async def test_disabled_source_cannot_refresh(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path)
    with pytest.raises(ProviderError, match="disabled"):
        await value.refresh_vacancy(SimpleNamespace(source="hh", external_id=vacancy.external_id))


def channel_post(username="workitkz", chat_id=-1001234567890):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, username=username, type="channel"),
        message_id=123,
        date=utcnow(),
        caption=None,
        text=(
            "Junior Python Backend Developer\nAstana, Kazakhstan\n"
            "Python FastAPI PostgreSQL. Mentorship."
        ),
    )


@pytest.mark.parametrize(
    "configured,username,chat_id",
    [
        (["workitkz"], "workitkz", -1001234567890),
        (["-1001234567890"], None, -1001234567890),
    ],
)
async def test_bot_channel_post_ingestion_requires_exact_allowlist(
    settings, tmp_path, configured, username, chat_id
):
    value = registry(settings, tmp_path, {"telegram_channels": configured})
    matcher = Mock(evaluate=Mock(return_value=Match(90, "test match", True)))
    assert await value.ingest_channel_post(channel_post(username, chat_id), matcher)
    assert value.repo.upsert.await_count == 1
    saved_job = value.repo.upsert.await_args.args[0]
    assert saved_job.external_id == f"{chat_id}:123"
    assert await value.repo.setting("telegram_last_post")


async def test_unauthorized_bot_channel_post_is_ignored_before_matching(settings, tmp_path):
    value = registry(settings, tmp_path, {"telegram_channels": ["workitkz"]})
    matcher = Mock()
    assert not await value.ingest_channel_post(
        channel_post("unlisted_jobs", -1009876543210), matcher
    )
    value.repo.upsert.assert_not_awaited()
    matcher.evaluate.assert_not_called()
    assert await value.repo.setting("last_successful_collection") is None


async def test_removed_channel_cannot_use_stored_post_fallback(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path, {"telegram_channels": ["workitkz"]})
    data = vacancy.model_dump()
    data.update(
        source="telegram", external_id="-1001234567890:123", url="https://t.me/workitkz/123"
    )
    stored = SimpleNamespace(**data)
    assert (await value.refresh_vacancy(stored)).external_id == stored.external_id
    await value.change_channel("workitkz", remove=True)
    with pytest.raises(ProviderError, match="no longer configured"):
        await value.refresh_vacancy(stored)


async def test_edited_allowlisted_post_that_is_no_longer_a_job_is_deactivated(settings, tmp_path):
    value = registry(settings, tmp_path, {"telegram_channels": ["workitkz"]})
    message = channel_post()
    message.text = "This post has been withdrawn."
    assert not await value.ingest_channel_post(message, Mock())
    value.repo.upsert.assert_not_awaited()
    value.repo.deactivate.assert_awaited_once_with("telegram", "-1001234567890:123")


@pytest.mark.integration
async def test_unknown_publication_uses_first_collection_without_refreshing_age(rig, vacancy):
    job = vacancy.model_copy(update={"source": "lever:example", "published_at": None})
    await rig.repo.upsert(job, rig.matcher.evaluate(job))
    stored = await rig.repo.random()
    original_collection = stored.collected_at
    await rig.repo.upsert(job, rig.matcher.evaluate(job))
    updated = await rig.repo.random()
    assert updated.published_at is None and updated.collected_at == original_collection
    async with rig.db.sessions() as session, session.begin():
        row = await session.get(Vacancy, updated.id)
        row.collected_at = utcnow() - timedelta(days=8)
    await rig.repo.expire()
    assert await rig.repo.random() is None
    async with rig.db.sessions() as session:
        row = await session.scalar(select(Vacancy))
        assert row.is_active is False


@pytest.mark.integration
async def test_later_undated_board_listing_keeps_known_publication(rig, vacancy):
    published = utcnow() - timedelta(days=2)
    job = vacancy.model_copy(update={"source": "greenhouse:example", "published_at": published})
    await rig.repo.upsert(job, rig.matcher.evaluate(job))
    undated = job.model_copy(update={"published_at": None})
    await rig.repo.upsert(undated, rig.matcher.evaluate(undated))
    assert (await rig.repo.random()).published_at == published


@pytest.mark.integration
async def test_diagnostics_count_rejections_without_post_contents(rig, vacancy, tmp_path):
    value = registry(rig.settings, tmp_path, boards("one"), repo=rig.repo)
    rejected = vacancy.model_copy(
        update={
            "source": "greenhouse:one",
            "title": "Senior Python Developer",
            "published_at": None,
        }
    )
    value.providers = {"greenhouse:one": FakeProvider([rejected])}
    await Collector(rig.repo, value, rig.matcher).run()
    assert (await value.health())["greenhouse:one"]["rejected"] == {
        "Требуется старший специалист": 1
    }


@pytest.mark.integration
async def test_collector_records_partial_success_and_retains_available_source(
    rig, vacancy, tmp_path
):
    value = registry(
        rig.settings,
        tmp_path,
        {
            "headhunter_enabled": True,
            "company_boards": [{"kind": "lever", "board": "example", "company": "Example"}],
        },
        repo=rig.repo,
    )
    available = vacancy.model_copy(update={"source": "lever:example", "published_at": None})
    value.providers = {
        "hh": FakeProvider(error=ProviderError("unavailable")),
        "lever:example": FakeProvider([available]),
    }
    result = await Collector(rig.repo, value, rig.matcher).run()
    assert result == {"status": "partial", "collected": 1, "stored": 1, "new_matching": 1}
    assert (await rig.repo.collection_history())[0]["status"] == "partial"
    assert await rig.repo.setting("last_successful_collection")
    assert (await rig.repo.random()).source == "lever:example"


@pytest.mark.integration
async def test_refresh_disclosing_old_original_publication_prevents_delivery(rig, vacancy):
    undated = vacancy.model_copy(update={"published_at": None})
    await rig.repo.upsert(undated, rig.matcher.evaluate(undated))
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    assert await rig.notifications.enqueue("undated-slot", utcnow()) == 1
    rig.provider.refresh = AsyncMock(
        return_value=vacancy.model_copy(
            update={
                "published_at": utcnow() - timedelta(days=10),
            }
        )
    )
    assert await rig.notifications.dispatch() == 0
    rig.sender.send.assert_not_awaited()


class SnapshotProvider(FakeProvider):
    complete_snapshot = True

    def __init__(self, rows=(), error=None, truncated=False):
        super().__init__(rows, error)
        self.truncated = truncated


class SlowProvider(FakeProvider):
    async def collect(self):
        for row in self.rows:
            yield row
        await asyncio.sleep(10)
        yield self.rows[0]


def boards(*names, interval=3):
    return {
        "headhunter_enabled": False,
        "company_boards": [
            {"kind": "greenhouse", "board": name, "company": name, "interval_hours": interval}
            for name in names
        ],
    }


async def test_sources_follow_their_interval_and_force_ignores_it(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path, boards("one"))
    row = vacancy.model_copy(update={"source": "greenhouse:one"})
    value.providers = {"greenhouse:one": FakeProvider([row])}
    assert len([r async for r in value.collect()]) == 1
    health = (await value.health())["greenhouse:one"]
    assert health["status"] == "ok" and health["collected"] == 1 and health["fetched"] == 1
    assert health["consecutive_failures"] == 0 and health["last_success_at"]
    next_at = datetime.fromisoformat(health["next_attempt_at"])
    assert timedelta(hours=2, minutes=59) < next_at - utcnow() <= timedelta(hours=3)
    # Not due: skipped without a request and without failing the run.
    assert [r async for r in value.collect()] == []
    assert "greenhouse:one" not in value.last_results
    assert len([r async for r in value.collect(force=True)]) == 1


def quick_timeout(value, seconds):
    # Bypass validation (minimum 30 s) to exercise the real asyncio deadline quickly.
    return value.settings.model_construct(
        **{**value.settings.__dict__, "source_timeout_seconds": seconds}
    )


async def test_slow_source_times_out_without_stopping_others(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path, boards("slow", "fast"))
    value.settings = quick_timeout(value, 0.05)
    slow = vacancy.model_copy(update={"source": "greenhouse:slow", "external_id": "s"})
    fast = vacancy.model_copy(update={"source": "greenhouse:fast", "external_id": "f"})
    value.providers = {
        "greenhouse:slow": SlowProvider([slow]),
        "greenhouse:fast": FakeProvider([fast]),
    }
    started = asyncio.get_running_loop().time()
    rows = [r.external_id async for r in value.collect()]
    assert asyncio.get_running_loop().time() - started < 5
    assert rows == ["s", "f"]
    assert value.last_results["greenhouse:slow"]["status"] == "failed"
    assert "time limit" in value.last_results["greenhouse:slow"]["detail"]
    assert value.last_results["greenhouse:fast"]["status"] == "ok"


async def test_storage_time_does_not_count_against_source_budget(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path, boards("one"))
    value.settings = quick_timeout(value, 0.2)
    rows = [vacancy.model_copy(update={"external_id": str(i)}) for i in range(3)]
    value.providers = {"greenhouse:one": FakeProvider(rows)}
    async for _ in value.collect():
        await asyncio.sleep(0.1)  # Slow consumer (database writes), fast provider.
    assert value.last_results["greenhouse:one"]["status"] == "ok"


async def test_real_timeout_bounds_provider_time(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path, boards("slow"))
    value.settings = quick_timeout(value, 0.05)
    row = vacancy.model_copy(update={"source": "greenhouse:slow"})
    value.providers = {"greenhouse:slow": SlowProvider([row])}
    with pytest.raises(ProviderError, match="No configured"):
        _ = [r async for r in value.collect()]
    assert "time limit" in value.last_results["greenhouse:slow"]["detail"]


async def test_repeated_failures_back_off_and_cooldown_sets_next_attempt(settings, tmp_path):
    value = registry(settings, tmp_path, boards("down", interval=2))
    value.providers = {"greenhouse:down": FakeProvider(error=ProviderError("Company API HTTP 403"))}
    with pytest.raises(ProviderError):
        _ = [r async for r in value.collect()]
    first = (await value.health())["greenhouse:down"]
    assert first["status"] == "failed" and first["consecutive_failures"] == 1
    assert first["next_attempt_at"] is None  # One failure: retry on the next run.
    assert first["last_error"] == "Company API HTTP 403"
    with pytest.raises(ProviderError):
        _ = [r async for r in value.collect()]
    second = (await value.health())["greenhouse:down"]
    assert second["consecutive_failures"] == 2
    assert datetime.fromisoformat(second["next_attempt_at"]) > utcnow() + timedelta(hours=1)
    # Still backing off: not attempted, so the run is not a failure.
    assert [r async for r in value.collect()] == []

    retry_at = utcnow() + timedelta(hours=5)
    value.providers = {"greenhouse:down": FakeProvider(error=ProviderCooldown(retry_at))}
    with pytest.raises(ProviderError):
        _ = [r async for r in value.collect(force=True)]
    cooled = (await value.health())["greenhouse:down"]
    assert cooled["status"] == "cooldown"
    assert cooled["next_attempt_at"] == retry_at.isoformat()


async def test_complete_snapshot_closes_missing_postings_only_when_untruncated(
    settings, vacancy, tmp_path
):
    value = registry(settings, tmp_path, boards("full", "part"))
    full = vacancy.model_copy(update={"source": "greenhouse:full", "external_id": "1"})
    old = vacancy.model_copy(
        update={
            "source": "greenhouse:full",
            "external_id": "2",
            "published_at": utcnow() - timedelta(days=30),
        }
    )
    part = vacancy.model_copy(update={"source": "greenhouse:part", "external_id": "3"})
    value.providers = {
        "greenhouse:full": SnapshotProvider([full, old]),
        "greenhouse:part": SnapshotProvider([part], truncated=True),
    }
    rows = [r.external_id async for r in value.collect()]
    assert rows == ["1", "3"]  # Old postings are not stored but remain "seen".
    value.repo.deactivate_missing.assert_awaited_once_with("greenhouse:full", {"1", "2"})


async def test_linkedin_not_due_is_reported_from_budget(settings, tmp_path):
    value = registry(settings, tmp_path, {"headhunter_enabled": False})
    skipped = FakeProvider()
    skipped.skipped_until = utcnow() + timedelta(hours=20)
    value.providers = {"linkedin_search": skipped}
    value.reload = AsyncMock()
    value.intervals = {"linkedin_search": None}
    next_run = utcnow() + timedelta(hours=20)
    value.brave_budget = SimpleNamespace(
        status=AsyncMock(return_value={"next_collection_at": next_run.isoformat()})
    )
    assert [r async for r in value.collect()] == []
    entry = (await value.health())["linkedin_search"]
    assert entry["status"] == "not_due" and "last_success_at" not in entry
    assert entry["next_attempt_at"] == next_run.isoformat()


async def test_record_outcome_merges_counts_for_attempted_sources(settings, vacancy, tmp_path):
    value = registry(settings, tmp_path, boards("one"))
    value.providers = {"greenhouse:one": FakeProvider([vacancy])}
    _ = [r async for r in value.collect()]
    await value.record_outcome({"greenhouse:one": {"stored": 1, "new": 1, "new_matching": 1}})
    entry = (await value.health())["greenhouse:one"]
    assert entry["new_matching"] == 1 and entry["last_new_matching_at"]
    assert entry["duplicates"] == 0


async def test_feed_refresh_keeps_stored_copy(settings, vacancy, tmp_path):
    from jobradar.providers.feeds import STORED

    value = registry(settings, tmp_path, {"headhunter_enabled": False})
    provider = FakeProvider()
    provider.refresh = AsyncMock(return_value=STORED)
    value.reload = AsyncMock()
    value.providers = {"rss:habr_career": provider}
    data = vacancy.model_dump() | {"source": "rss:habr_career", "url": str(vacancy.url)}
    stored = Vacancy(**data, relevance_score=80, matching_reason="ok")
    fresh = await value.refresh_vacancy(stored)
    assert fresh.title == vacancy.title and fresh.source == "rss:habr_career"


async def test_configured_feeds_and_boards_are_built_from_config(settings, tmp_path):
    config = {
        "headhunter_enabled": False,
        "company_boards": [
            {"kind": "greenhouse", "board": "wolt", "company": "Wolt"},
            {"kind": "lever", "board": "off", "company": "Off", "enabled": False},
            {
                "kind": "wordpress",
                "board": "indrive",
                "company": "inDrive",
                "url": "https://careers.indrive.com",
                "post_type": "open_position",
            },
        ],
        "job_feeds": [
            {"kind": "himalayas", "searches": [{"q": "python"}]},
            {"kind": "jobicy", "enabled": False},
            {
                "kind": "rss",
                "name": "habr_career",
                "format": "habr_career",
                "urls": ["https://career.habr.com/vacancies/rss?city_id=682"],
            },
        ],
    }
    value = registry(settings, tmp_path, config)
    await value.reload()
    assert set(value.providers) == {
        "greenhouse:wolt",
        "wordpress:indrive",
        "himalayas",
        "rss:habr_career",
    }
    assert value.intervals["greenhouse:wolt"] == timedelta(hours=3)
    assert value.intervals["himalayas"] == timedelta(hours=6)
    first = value.providers["himalayas"]
    await value.reload()
    assert value.providers["himalayas"] is first  # Unchanged config keeps pacing state.
    status = await value.status()
    assert [feed["kind"] for feed in status["feeds"]] == ["himalayas", "jobicy", "rss"]


def test_repository_config_is_valid_and_has_no_secrets():
    from pathlib import Path

    from jobradar.sources import load_sources

    path = Path(__file__).parents[1] / "config/sources.json"
    config = load_sources(path)
    assert {feed.source for feed in config.job_feeds} >= {
        "himalayas",
        "jobicy",
        "rss:habr_career",
        "youngjunior",
    }
    assert {"kzdatajobs", "kbtucareer", "careercentervacancies", "it_interns"} <= set(
        config.telegram_channels
    )
    assert {"ashby:higgsfieldai", "ashby:supabase", "smartrecruiters:NazarbayevUniversity1"} <= {
        board.source for board in config.company_boards
    }
    assert len(config.linkedin_queries) == 12
    text = path.read_text(encoding="utf-8").lower()
    assert "token" not in text and "api_key" not in text and "password" not in text
