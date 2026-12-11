import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message

from jobradar.models import utcnow
from jobradar.providers.hh import ProviderCooldown, ProviderError
from jobradar.providers.telegram_channels import (
    TelegramChannelProvider,
    channel_reference,
    normalize_channel_post,
)

CHAT_ID = -1001234567890
TEXT = "#vacancy\nJunior Python Backend Developer\nAstana, Kazakhstan\nPython FastAPI PostgreSQL."


def post(text=TEXT, message_id=5, date=None, username="python_jobs"):
    return SimpleNamespace(
        text=text,
        message_id=message_id,
        date=date or utcnow(),
        chat=SimpleNamespace(id=CHAT_ID, username=username),
    )


@pytest.mark.parametrize(
    "title",
    [
        "Data Science Intern",
        "Junior Data Scientist",
        "NLP Intern",
        "Computer Vision Intern",
        "Стажёр Data Science",
        "Младший исследователь данных",
    ],
)
def test_telegram_extracts_ai_data_role_before_stack(title):
    row = normalize_channel_post(
        post(f"Вакансия: {title}\nЛокация: Астана\nPython pandas scikit-learn statistics.")
    )
    assert row is not None and row.title == title and row.location == "Astana"


def fake_client(messages=None, authorized=True):
    entity = SimpleNamespace(id=1234567890, username="python_jobs", broadcast=True)

    async def history(*args, **kwargs):
        assert kwargs["limit"] == 100
        for message in messages or []:
            yield message

    return SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        is_user_authorized=AsyncMock(return_value=authorized),
        get_entity=AsyncMock(return_value=entity),
        iter_messages=history,
        get_messages=AsyncMock(),
    )


def test_normalizes_real_message_fields_without_invention():
    vacancy = normalize_channel_post(post())
    assert vacancy.title == "Junior Python Backend Developer"
    assert vacancy.source == "telegram" and vacancy.external_id == f"{CHAT_ID}:5"
    assert str(vacancy.url) == "https://t.me/python_jobs/5"
    assert vacancy.location == "Astana" and vacancy.country == "Kazakhstan"
    assert vacancy.salary_from is None and vacancy.company is None
    assert vacancy.experience_requirement is None and vacancy.skills == []


def test_aiogram_caption_and_private_channel_url():
    message = Message(
        message_id=8, date=utcnow(), chat=Chat(id=CHAT_ID, type="channel"), caption=TEXT
    )
    vacancy = normalize_channel_post(message)
    assert str(vacancy.url) == "https://t.me/c/1234567890/8"
    assert vacancy.external_id == f"{CHAT_ID}:8"


@pytest.mark.parametrize(
    "text", [None, "", "Python course in Kazakhstan", "Remote Python Developer"]
)
def test_does_not_invent_job_or_geo(text):
    assert normalize_channel_post(post(text)) is None


def test_rejects_missing_real_date():
    assert normalize_channel_post(post(date=datetime(2026, 1, 1))) is None


@pytest.mark.parametrize(
    "geo",
    [
        "Remote worldwide",
        "Remote from anywhere in the world",
        "Удалённо из любой страны",
    ],
)
def test_worldwide_remote_is_explicit_without_inventing_country(geo):
    vacancy = normalize_channel_post(post(f"Junior Python Backend Developer\n{geo}"))
    assert vacancy is not None
    assert vacancy.location == "Worldwide remote" and vacancy.country is None


def test_worldwide_remote_keeps_restrictions_for_matching(settings):
    from jobradar.matching import Matcher
    from jobradar.search import SearchConfig

    vacancy = normalize_channel_post(
        post("Junior Python Backend Developer\nRemote worldwide. US only. Python FastAPI.")
    )
    assert vacancy is not None
    assert not Matcher(settings, SearchConfig()).evaluate(vacancy).eligible


@pytest.mark.parametrize(
    "value,expected",
    [
        ("@Python_Jobs", "python_jobs"),
        ("https://t.me/Python_Jobs", "python_jobs"),
        (CHAT_ID, CHAT_ID),
        (str(CHAT_ID), CHAT_ID),
    ],
)
def test_valid_configured_channels(value, expected):
    assert channel_reference(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://evil.example/channel",
        "https://t.me/+invite",
        "a/b",
        123,
        "https://t.me/python_jobs/5",
        "-12345",
    ],
)
def test_invalid_channel_configs(value):
    with pytest.raises(ValueError):
        channel_reference(value)


async def test_bounded_collection_only_configured_channel_and_recent_posts(settings):
    messages = [
        SimpleNamespace(id=5, text=TEXT, date=utcnow()),
        SimpleNamespace(id=4, text=TEXT, date=utcnow() - timedelta(days=10)),
        SimpleNamespace(id=3, text=TEXT, date=utcnow()),
    ]
    client = fake_client(messages)
    provider = TelegramChannelProvider(settings, ["@python_jobs"], client_factory=lambda: client)
    rows = [row async for row in provider.collect()]
    assert len(rows) == 1 and rows[0].external_id == f"{CHAT_ID}:5"
    client.get_entity.assert_awaited_once_with("python_jobs")
    client.disconnect.assert_awaited_once()


async def test_unauthorized_session_does_not_start_login(settings):
    client = fake_client(authorized=False)
    provider = TelegramChannelProvider(settings, ["python_jobs"], client_factory=lambda: client)
    with pytest.raises(ProviderError, match="unauthorized"):
        _ = [row async for row in provider.collect()]
    client.get_entity.assert_not_awaited()
    client.disconnect.assert_awaited_once()


async def test_refresh_cannot_read_unconfigured_channel(settings):
    client = fake_client()
    provider = TelegramChannelProvider(settings, ["python_jobs"], client_factory=lambda: client)
    with pytest.raises(ProviderError, match="not configured"):
        await provider.refresh("-1002222222222:5")
    client.get_messages.assert_not_awaited()


async def test_refresh_existing_or_deleted_post(settings):
    client = fake_client()
    client.get_messages.return_value = SimpleNamespace(id=5, text=TEXT, date=utcnow())
    provider = TelegramChannelProvider(settings, ["python_jobs"], client_factory=lambda: client)
    assert (await provider.refresh(f"{CHAT_ID}:5")).title == "Junior Python Backend Developer"
    client.get_messages.return_value = None
    assert await provider.refresh(f"{CHAT_ID}:5") is None


async def test_full_flood_wait_persisted_and_no_next_request(settings):
    class FloodWaitError(Exception):
        seconds = 600

    saved = {}

    async def save(key, value):
        saved[key] = value

    store = SimpleNamespace(
        setting=AsyncMock(side_effect=lambda key: saved.get(key)),
        set_setting=AsyncMock(side_effect=save),
    )
    client = fake_client()
    client.get_entity.side_effect = FloodWaitError()
    provider = TelegramChannelProvider(
        settings, ["python_jobs"], client_factory=lambda: client, cooldown_store=store
    )
    before = utcnow()
    with pytest.raises(ProviderCooldown) as exc:
        _ = [row async for row in provider.collect()]
    assert exc.value.retry_at >= before + timedelta(seconds=600)
    with pytest.raises(ProviderCooldown):
        _ = [row async for row in provider.collect()]
    assert client.connect.await_count == 1


async def test_timeout_sanitized_and_disconnected(settings):
    client = fake_client()
    client.get_entity.side_effect = TimeoutError("sensitive detail")
    provider = TelegramChannelProvider(settings, ["python_jobs"], client_factory=lambda: client)
    with pytest.raises(ProviderError) as exc:
        _ = [row async for row in provider.collect()]
    assert "sensitive" not in str(exc.value)
    client.disconnect.assert_awaited_once()


async def test_private_channel_resolves_only_existing_dialog_without_join(settings):
    client = fake_client()
    client.get_entity.side_effect = ValueError("No cached access hash")
    entity = SimpleNamespace(id=1234567890, username=None, broadcast=True)
    client.get_dialogs = AsyncMock(return_value=[SimpleNamespace(entity=entity)])
    client.get_messages.return_value = SimpleNamespace(id=5, text=TEXT, date=utcnow())
    provider = TelegramChannelProvider(settings, [CHAT_ID], client_factory=lambda: client)
    vacancy = await provider.refresh(f"{CHAT_ID}:5")
    assert str(vacancy.url) == "https://t.me/c/1234567890/5"
    client.get_dialogs.assert_awaited_once_with(limit=200)


async def test_private_channel_without_authorized_dialog_fails_closed(settings):
    client = fake_client()
    client.get_entity.side_effect = ValueError("No cached access hash")
    client.get_dialogs = AsyncMock(return_value=[])
    provider = TelegramChannelProvider(settings, [CHAT_ID], client_factory=lambda: client)
    with pytest.raises(ProviderError, match="Could not resolve"):
        await provider.refresh(f"{CHAT_ID}:5")
    client.get_messages.assert_not_awaited()


async def test_inaccessible_channel_does_not_block_other_configured_channel(settings):
    client = fake_client([SimpleNamespace(id=5, text=TEXT, date=utcnow())])
    entity = SimpleNamespace(id=1234567890, username="python_jobs", broadcast=True)
    client.get_entity.side_effect = [ValueError("not accessible"), entity]
    provider = TelegramChannelProvider(
        settings,
        ["deleted_jobs", "python_jobs"],
        client_factory=lambda: client,
    )
    rows = [row async for row in provider.collect()]
    assert len(rows) == 1
    assert provider.errors == {"deleted_jobs": "ValueError"}
    assert provider.channel_results["deleted_jobs"]["status"] == "failed"
    assert provider.channel_results["python_jobs"] == {"status": "ok", "collected": 1}


async def test_all_inaccessible_channels_raise_and_report_failures(settings):
    client = fake_client()
    client.get_entity.side_effect = ValueError("not accessible")
    provider = TelegramChannelProvider(
        settings,
        ["deleted_jobs", "another_jobs"],
        client_factory=lambda: client,
    )
    with pytest.raises(ProviderError, match="No configured Telegram channels"):
        _ = [row async for row in provider.collect()]
    assert set(provider.errors) == {"deleted_jobs", "another_jobs"}
    assert all(item["status"] == "failed" for item in provider.channel_results.values())
    client.disconnect.assert_awaited_once()


async def test_refresh_skips_unrelated_unresolvable_configured_channel(settings):
    client = fake_client()
    entity = SimpleNamespace(id=1234567890, username="python_jobs", broadcast=True)
    client.get_entity.side_effect = [ValueError("not accessible"), entity]
    client.get_messages.return_value = SimpleNamespace(id=5, text=TEXT, date=utcnow())
    provider = TelegramChannelProvider(
        settings,
        ["deleted_jobs", "python_jobs"],
        client_factory=lambda: client,
    )
    assert (await provider.refresh(f"{CHAT_ID}:5")).external_id == f"{CHAT_ID}:5"
    client.get_messages.assert_awaited_once_with(entity, ids=5)


def test_session_writer_preserves_env_and_does_not_print(tmp_path, capsys):
    script = Path(__file__).resolve().parents[1] / "scripts/telegram_session.py"
    spec = importlib.util.spec_from_file_location("telegram_session_script", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = tmp_path / ".env"
    env.write_text("BOT_TOKEN=test\nTELEGRAM_SESSION=old\n", encoding="utf-8")
    module.save_session(env, "new-secret-session")
    assert "BOT_TOKEN=test" in env.read_text(encoding="utf-8")
    assert "TELEGRAM_SESSION='new-secret-session'" in env.read_text(encoding="utf-8")
    assert "new-secret-session" not in capsys.readouterr().out
