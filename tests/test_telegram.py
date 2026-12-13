import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from jobradar.models import Vacancy, utcnow
from jobradar.notifications import DeliveryError
from jobradar.preferences import CATEGORY_LABELS, VacancyFilters
from jobradar.telegram import (
    Commands,
    PrivateAdminMiddleware,
    TelegramSender,
    create_dispatcher,
    render_vacancy,
)


def filter_commands(settings, prefs=None):
    current = prefs or VacancyFilters()

    async def get():
        return current.model_copy(deep=True)

    async def put(value):
        nonlocal current
        current = value.model_copy(deep=True)
        return current

    repo = SimpleNamespace(
        settings=settings,
        preferences=AsyncMock(side_effect=get),
        set_preferences=AsyncMock(side_effect=put),
    )
    sender = SimpleNamespace(send_text=AsyncMock())
    return Commands(repo, sender), repo, sender


async def test_filter_menu_persists_categories_and_both_scopes(settings):
    commands, repo, sender = filter_commands(settings)
    await commands.execute("filters")
    text, keyboard = sender.send_text.await_args.args
    assert "веб-ленте и рассылке" in text
    assert "не тратят запросы" in text
    assert any(
        button.callback_data == "filter:category:data_analyst"
        for row in keyboard.inline_keyboard
        for button in row
    )
    await commands.filter_menu("category:backend")
    assert "backend" not in (await repo.preferences()).categories
    await commands.filter_menu("experience")
    await commands.filter_menu("place:kz")
    text, _, _ = await commands.filter_menu("score:55")
    prefs = await repo.preferences()
    assert prefs.no_experience and prefs.place == "kz" and prefs.minimum_score == 55
    assert "автоуведомления: от 70" in text


async def test_filter_menu_cannot_disable_last_category_and_reset_is_complete(settings):
    commands, repo, _ = filter_commands(
        settings,
        VacancyFilters(
            categories=["data_analyst"],
            place="remote",
            no_experience=True,
            minimum_score=85,
        ),
    )
    _, _, notice = await commands.filter_menu("category:data_analyst")
    assert "хотя бы одно" in notice
    repo.set_preferences.assert_not_awaited()
    await commands.filter_menu("reset")
    assert (await repo.preferences()).categories == list(CATEGORY_LABELS)
    assert (await repo.preferences()).model_dump() == VacancyFilters().model_dump()


async def test_concurrent_filter_taps_keep_both_category_changes(settings):
    current = VacancyFilters()

    async def get():
        snapshot = current.model_copy(deep=True)
        await asyncio.sleep(0)  # Model a database read that lets another callback start.
        return snapshot

    async def put(value):
        nonlocal current
        await asyncio.sleep(0)
        current = value.model_copy(deep=True)
        return current

    repo = SimpleNamespace(settings=settings, preferences=get, set_preferences=put)
    commands = Commands(repo, SimpleNamespace())
    await asyncio.gather(
        commands.filter_menu("category:backend"),
        commands.filter_menu("category:ml_ai"),
    )
    assert current.categories == ["data_science", "data_analyst", "data_engineering"]


@pytest.mark.parametrize("action", ["category:unknown", "place:unknown", "score:1", "anything"])
async def test_invalid_filter_callback_does_not_change_settings(settings, action):
    commands, repo, _ = filter_commands(settings)
    with pytest.raises(ValueError):
        await commands.filter_menu(action)
    repo.set_preferences.assert_not_awaited()


async def test_filter_callback_requires_owner_and_edits_existing_menu(settings):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Фильтры", callback_data="filters")]]
    )
    commands = SimpleNamespace(
        execute=AsyncMock(),
        filter_menu=AsyncMock(return_value=("Фильтры сохранены", keyboard, "Сохранено")),
    )
    dispatcher = create_dispatcher(settings, commands)
    bot = Bot("123456:unit-test-not-a-real-token")
    bot.session = AsyncMock()
    try:
        for update_id, owner in enumerate([999, 123456], start=1):
            callback = CallbackQuery(
                id=str(update_id),
                from_user=User(id=owner, is_bot=False, first_name="Owner"),
                chat_instance="1",
                message=message(owner, owner),
                data="filter:experience",
            )
            await dispatcher.feed_update(bot, Update(update_id=update_id, callback_query=callback))
        commands.filter_menu.assert_awaited_once_with("experience")
        commands.execute.assert_not_awaited()
    finally:
        await bot.session.close()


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
        telegram_delivery=asyncio.Lock(),
        listing=AsyncMock(return_value=([vacancy], 1)),
        view=AsyncMock(),
    )
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    await Commands(repo, sender).execute(command)
    sender.send.assert_awaited_once_with(vacancy)
    repo.view.assert_awaited_once_with(1, "manual")
    if command != "random":
        assert repo.listing.await_args.kwargs["unseen"]
        assert repo.listing.await_args.kwargs["sort"] == command


@pytest.mark.parametrize("command", ["pause", "resume"])
async def test_pause_commands(command, settings):
    repo = SimpleNamespace(settings=settings, set_setting=AsyncMock())
    sender = SimpleNamespace(send_text=AsyncMock())
    await Commands(repo, sender).execute(command)
    repo.set_setting.assert_awaited_once_with("notifications_paused", command == "pause")


async def test_no_vacancy(settings):
    repo = SimpleNamespace(
        settings=settings,
        random=AsyncMock(return_value=None),
        telegram_delivery=asyncio.Lock(),
        listing=AsyncMock(return_value=([], 0)),
    )
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    await Commands(repo, sender).execute("random")
    sender.send.assert_not_awaited()
    assert "пока нет" in sender.send_text.await_args.args[0]


async def test_failure_does_not_mark_view(settings):
    repo = SimpleNamespace(
        settings=settings,
        random=AsyncMock(return_value=SimpleNamespace(id=1)),
        view=AsyncMock(),
        telegram_delivery=asyncio.Lock(),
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


def stored(vacancy, **update):
    data = vacancy.model_dump() | {"url": str(vacancy.url)}
    data.update(update)
    v = Vacancy(**data, relevance_score=82, matching_reason="Python backend")
    v.id = data.get("id", 7)
    return v


def test_card_separates_publication_from_discovery_and_credits_aggregator(vacancy):
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    v = stored(
        vacancy,
        source="himalayas",
        published_at=None,
        collected_at=datetime(2026, 12, 10, 4, 30, tzinfo=UTC),
    )
    text = render_vacancy(v, tz=ZoneInfo("Asia/Almaty"))
    assert "Дата публикации не указана источником" in text
    assert "Обнаружено JobRadar: 10.12.2026 09:30" in text  # Local time, not UTC.
    assert '<a href="https://himalayas.app">Himalayas</a>' in text

    dated = stored(
        vacancy,
        source="greenhouse:wolt",
        company="Wolt",
        published_at=utcnow(),
        collected_at=utcnow(),
    )
    text = render_vacancy(dated)
    assert "📅 Опубликовано:" in text and "(сегодня)" in text
    assert "Greenhouse · Wolt" in text and "<a href" not in text


def test_card_links_other_sources_and_marks_closed(vacancy):
    main = stored(vacancy, source="greenhouse:example", collected_at=utcnow(), is_active=False)
    other = stored(
        vacancy,
        id=8,
        source="telegram",
        url='https://t.me/jobs/5"><script>',
        collected_at=utcnow(),
    )
    text = render_vacancy(main, also=[other])
    assert "Вакансия закрыта" in text
    assert "🔁 Также опубликовано: <a href=" in text and "Telegram" in text
    assert "<script>" not in text


def test_keyboard_has_save_and_hide_actions(vacancy):
    from jobradar.telegram import ACTION, vacancy_keyboard

    keyboard = vacancy_keyboard(stored(vacancy, collected_at=utcnow()), saved=True)
    actions = [button.callback_data for button in keyboard.inline_keyboard[1]]
    assert actions == ["save:7", "hide:7"]
    assert keyboard.inline_keyboard[1][0].text.startswith("★")
    assert all(ACTION.fullmatch(action) for action in actions)
    assert not ACTION.fullmatch("save:0") and not ACTION.fullmatch("hide:1;drop")


async def test_sender_adds_duplicates_and_saved_state(vacancy):
    repo = SimpleNamespace(
        also_found=AsyncMock(return_value=[]), is_saved=AsyncMock(return_value=True)
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    v = stored(vacancy, collected_at=utcnow())
    await TelegramSender(bot, 123456, repo).send(v)
    repo.also_found.assert_awaited_once_with(v)
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[1][0].text.startswith("★")


async def test_search_command_uses_keyword_listing(settings):
    vacancy = SimpleNamespace(id=1)
    repo = SimpleNamespace(
        settings=settings,
        listing=AsyncMock(return_value=([vacancy], 4)),
        view=AsyncMock(),
        telegram_delivery=asyncio.Lock(),
    )
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    await Commands(repo, sender).execute("search", "  FastAPI   Астана ")
    repo.listing.assert_awaited_once_with(
        limit=settings.latest_count,
        keyword="FastAPI Астана",
        sort="best",
        unseen=True,
        seen_only=False,
        below_threshold=False,
    )
    assert "найдено 4" in sender.send_text.await_args.args[0]
    sender.send.assert_awaited_once_with(vacancy)
    repo.view.assert_awaited_once_with(1, "manual")

    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    await Commands(repo, sender).execute("search", "")
    assert "Формат" in sender.send_text.await_args.args[0]


async def test_saved_command_and_actions(settings):
    vacancy = SimpleNamespace(id=3)
    repo = SimpleNamespace(
        settings=settings,
        saved=AsyncMock(return_value=[vacancy]),
        toggle_saved=AsyncMock(return_value=True),
        hide=AsyncMock(side_effect=LookupError),
    )
    sender = SimpleNamespace(send=AsyncMock(), send_text=AsyncMock())
    commands = Commands(repo, sender)
    await commands.execute("saved")
    sender.send.assert_awaited_once_with(vacancy)
    assert await commands.act("save", 3) == ("⭐ Сохранено", True)
    text, state = await commands.act("hide", 3)
    assert "удалена" in text and state is None


async def test_dispatcher_routes_actions_only_for_owner(settings):
    commands = SimpleNamespace(execute=AsyncMock(), act=AsyncMock(return_value=("ok", None)))
    dispatcher = create_dispatcher(settings, commands)
    bot = Bot("123456:unit-test-not-a-real-token")
    bot.session = AsyncMock()

    def callback(user_id, data):
        return CallbackQuery(
            id="1",
            from_user=User(id=user_id, is_bot=False, first_name="X"),
            chat_instance="1",
            message=message(user_id, user_id),
            data=data,
        )

    try:
        await dispatcher.feed_update(
            bot, Update(update_id=1, callback_query=callback(999, "hide:5"))
        )
        commands.act.assert_not_awaited()
        await dispatcher.feed_update(
            bot, Update(update_id=2, callback_query=callback(123456, "save:5"))
        )
        commands.act.assert_awaited_once_with("save", 5)
        await dispatcher.feed_update(
            bot, Update(update_id=3, message=message(text="/search python"))
        )
        commands.execute.assert_awaited_once_with("search", "python")
    finally:
        await bot.session.close()


def test_sources_diagnostics_render(settings):
    from zoneinfo import ZoneInfo

    from jobradar.telegram import render_sources

    status = {
        "telegram": {"channels": ["workitkz"], "account_reader_configured": True},
        "headhunter": {"enabled": True},
        "linkedin": {
            "enabled": True,
            "search_key_configured": True,
            "budget": {
                "requests_reserved": 24,
                "request_limit": 800,
                "collection_interval_hours": 24,
            },
        },
        "companies": [{"kind": "greenhouse", "board": "wolt", "company": "Wolt"}],
        "health": {
            "greenhouse:wolt": {
                "status": "ok",
                "last_attempt_at": "2026-12-11T06:00:00+00:00",
                "last_success_at": "2026-12-11T06:00:00+00:00",
                "fetched": 205,
                "collected": 7,
                "rejected": {"Требуется старший специалист": 4},
                "new_matching": 2,
                "next_attempt_at": "2026-12-11T09:00:00+00:00",
            },
            "hh": {
                "status": "failed",
                "last_attempt_at": "2026-12-11T06:00:00+00:00",
                "last_error": "HeadHunter HTTP 403 <b>",
                "collected": 0,
                "next_attempt_at": None,
            },
        },
    }
    text = render_sources(status, ZoneInfo("Asia/Almaty"))
    assert "✅ Greenhouse · Wolt: 11.12 11:00 · 11.12 11:00 · 205/7/2 · след. 11.12 14:00" in text
    assert "❌ HeadHunter" in text and "HTTP 403 &lt;b&gt;" in text
    assert "Требуется старший специалист — 4" in text
    assert "24/800" in text and len(text) <= 4000
