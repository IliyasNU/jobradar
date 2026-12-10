from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from jobradar.models import Vacancy, utcnow
from jobradar.notifications import DeliveryError
from jobradar.telegram import (
    Commands,
    PrivateAdminMiddleware,
    TelegramSender,
    create_dispatcher,
    render_vacancy,
)


def message(user_id=123456, chat_id=123456, text="/random", chat_type="private"):
    return Message(
        message_id=1,
        date=utcnow(),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        text=text,
    )


@pytest.mark.parametrize(
    "user_id,chat_id,chat_type,allowed",
    [
        (123456, 123456, "private", True),
        (999, 999, "private", False),
        (123456, -1001, "group", False),
        (999, 123456, "private", False),
    ],
)
async def test_authorization(user_id, chat_id, chat_type, allowed):
    handler = AsyncMock()
    await PrivateAdminMiddleware(123456)(
        handler, message(user_id, chat_id, chat_type=chat_type), {}
    )
    assert handler.await_count == int(allowed)


async def test_dispatcher_blocks_unauthorized_commands_and_callbacks(settings):
    commands = SimpleNamespace(execute=AsyncMock())
    dispatcher = create_dispatcher(settings, commands)
    bot = Bot("123456:unit-test-not-a-real-token")
    bot.session = AsyncMock()
    try:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message(text="/random")))
        commands.execute.assert_awaited_once_with("random")
        commands.execute.reset_mock()
        await dispatcher.feed_update(bot, Update(update_id=2, message=message(999, 999)))
        callback = CallbackQuery(
            id="1",
            from_user=User(id=999, is_bot=False, first_name="X"),
            chat_instance="1",
            message=message(999, 999),
            data="stats",
        )
        await dispatcher.feed_update(bot, Update(update_id=3, callback_query=callback))
        commands.execute.assert_not_awaited()
    finally:
        await bot.session.close()


async def test_channel_posts_use_separate_allowlist_ingestor(settings):
    commands = SimpleNamespace(execute=AsyncMock())
    ingestor = AsyncMock()
    dispatcher = create_dispatcher(settings, commands, ingestor)
    bot = Bot("123456:unit-test-not-a-real-token")
    bot.session = AsyncMock()
    post = Message(
        message_id=10,
        date=utcnow(),
        chat=Chat(
            id=-1001234567890,
            type="channel",
            username="workitkz",
        ),
        text="Junior Python Backend Developer\nAstana",
    )
    try:
        await dispatcher.feed_update(bot, Update(update_id=10, channel_post=post))
        ingestor.assert_awaited_once()
        commands.execute.assert_not_awaited()
    finally:
        await bot.session.close()


@pytest.mark.parametrize("command", ["random", "latest", "best"])
async def test_vacancy_commands(command, settings):
    vacancy = SimpleNamespace(id=1)
    repo = SimpleNamespace(
        settings=settings,
        random=AsyncMock(return_value=vacancy),
        listing=AsyncMock(return_value=([vacancy], 1)),
        view=AsyncMock(),
    )
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    await Commands(repo, sender).execute(command)
    sender.send.assert_awaited_once_with(vacancy)
    repo.view.assert_awaited_once_with(1, "manual")
    if command != "random":
        repo.listing.assert_awaited_once_with(limit=settings.latest_count, sort=command)


@pytest.mark.parametrize("command", ["pause", "resume"])
async def test_pause_commands(command, settings):
    repo = SimpleNamespace(settings=settings, set_setting=AsyncMock())
    sender = SimpleNamespace(send_text=AsyncMock())
    await Commands(repo, sender).execute(command)
    repo.set_setting.assert_awaited_once_with("notifications_paused", command == "pause")


async def test_no_vacancy(settings):
    repo = SimpleNamespace(settings=settings, random=AsyncMock(return_value=None))
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    await Commands(repo, sender).execute("random")
    sender.send.assert_not_awaited()
    assert "пока нет" in sender.send_text.await_args.args[0]


async def test_failure_does_not_mark_view(settings):
    repo = SimpleNamespace(
        settings=settings, random=AsyncMock(return_value=SimpleNamespace(id=1)), view=AsyncMock()
    )
    sender = SimpleNamespace(send=AsyncMock(side_effect=DeliveryError("network")))
    with pytest.raises(DeliveryError):
        await Commands(repo, sender).execute("random")
    repo.view.assert_not_awaited()


@pytest.mark.parametrize("rate_limit", [False, True])
async def test_sender_maps_errors(rate_limit):
    method = SendMessage(chat_id=123456, text="test")
    error = (
        TelegramRetryAfter(method=method, message="wait", retry_after=20)
        if rate_limit
        else (TelegramNetworkError(method=method, message="network"))
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
    with pytest.raises(DeliveryError) as exc:
        await TelegramSender(bot, 123456).send_text("test")
    assert bool(exc.value.retry_after) is rate_limit


def test_html_escaped_length_and_no_fabricated_salary(vacancy):
    data = vacancy.model_dump()
    data["url"] = str(data["url"])
    v = Vacancy(**data, relevance_score=90, matching_reason="<script>&" * 200)
    v.title, v.company = "<b>unsafe</b>" * 100, "<company>"
    text = render_vacancy(v)
    assert "&lt;b&gt;" in text and "&lt;company&gt;" in text
    assert "<script>" not in text and "💰" not in text
    assert len(text) < 4096
