import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from jobradar.collection import Collector
from jobradar.matching import Match
from jobradar.models import Vacancy, utcnow
from jobradar.providers.hh import ProviderError
from jobradar.providers.registry import ProviderRegistry
from jobradar.search import SearchConfig
from jobradar.sources import CompanyBoard, SourcesConfig, channel_name


class FakeRepository:
    def __init__(self):
        self.saved = {}
        self.upsert = AsyncMock()
        self.deactivate = AsyncMock()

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
    assert result == {"status": "partial", "collected": 1, "stored": 1}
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
