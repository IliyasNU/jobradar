import logging
from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from jobradar.config import Settings
from jobradar.models import Vacancy
from jobradar.notifications import DeliveryError
from jobradar.repository import Repository
from jobradar.scheduling import next_window

log = logging.getLogger(__name__)
COMMANDS = {
    "start": "О сервисе",
    "random": "Случайная вакансия",
    "latest": "Свежие вакансии",
    "best": "Лучшие совпадения",
    "stats": "Статистика",
    "pause": "Пауза уведомлений",
    "resume": "Включить уведомления",
    "status": "Состояние сервиса",
    "help": "Все команды",
    "sources": "Источники поиска",
    "addchannel": "Добавить канал: /addchannel @name",
    "removechannel": "Убрать канал: /removechannel @name",
}


def render_vacancy(v: Vacancy) -> str:
    safe = lambda value, limit: escape(str(value)[:limit])  # noqa: E731
    lines = ["🚀 <b>JobRadar — вакансия</b>", f"💼 <b>{safe(v.title, 320)}</b>"]
    if v.source == "linkedin_search":
        lines.append("🔎 Найдено в поисковом индексе. Актуальность проверьте на LinkedIn.")
    if v.company:
        lines.append(f"🏢 {safe(v.company, 200)}")
    if v.location:
        lines.append(f"📍 {safe(v.location, 200)}")
    if v.employment_format:
        lines.append(f"🏠 {safe(v.employment_format, 160)}")
    if v.experience_requirement:
        lines.append(f"🧑‍💻 Опыт: {safe(v.experience_requirement, 160)}")
    if v.salary_from is not None or v.salary_to is not None:
        fmt = lambda value: f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", " ")  # noqa: E731
        salary = (
            f"{fmt(v.salary_from)}–{fmt(v.salary_to)}"
            if (v.salary_from is not None and v.salary_to is not None)
            else f"от {fmt(v.salary_from)}"
            if v.salary_from is not None
            else f"до {fmt(v.salary_to)}"
        )
        tax = " (до налогов)" if v.salary_gross else " (на руки)" if v.salary_gross is False else ""
        lines.append(f"💰 {salary} {safe(v.salary_currency or '', 20)}{tax}")
    if v.skills:
        lines.append(f"🛠 {safe(' · '.join(v.skills), 300)}")
    label = (
        "Отличное"
        if v.relevance_score >= 85
        else "Хорошее"
        if v.relevance_score >= 70
        else "Возможное"
    )
    lines.extend(
        [
            f"🎯 {label} совпадение: <b>{v.relevance_score}/100</b>",
            f"✅ {safe(v.matching_reason, 600)}",
            (
                f"📅 Опубликовано: {v.published_at:%d.%m.%Y}"
                if v.published_at
                else "📅 Дата публикации не указана источником"
            ),
            f"📡 Источник: {safe(v.source, 80)}",
        ]
    )
    return "\n\n".join(lines)


def vacancy_keyboard(v: Vacancy) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Открыть вакансию", url=v.url)],
            [InlineKeyboardButton(text="🎲 Ещё вакансия", callback_data="random")],
        ]
    )


def menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎲 Случайная", callback_data="random"),
                InlineKeyboardButton(text="⭐ Лучшие", callback_data="best"),
                InlineKeyboardButton(text="🕒 Свежие", callback_data="latest"),
            ],
            [
                InlineKeyboardButton(text="⏸ Пауза", callback_data="pause"),
                InlineKeyboardButton(text="▶️ Продолжить", callback_data="resume"),
            ],
        ]
    )


class TelegramSender:
    def __init__(self, bot: Bot, admin_id: int):
        self.bot, self.admin_id = bot, admin_id

    async def send(self, vacancy: Vacancy) -> None:
        await self.send_text(render_vacancy(vacancy), vacancy_keyboard(vacancy))

    async def send_text(self, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
        try:
            await self.bot.send_message(
                self.admin_id,
                text,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except TelegramRetryAfter as exc:
            raise DeliveryError("telegram_rate_limit", retry_after=exc.retry_after) from None
        except (TelegramForbiddenError, TelegramUnauthorizedError, TelegramBadRequest) as exc:
            raise DeliveryError(type(exc).__name__, permanent=True) from None
        except (TelegramNetworkError, TelegramServerError) as exc:
            raise DeliveryError(type(exc).__name__) from None


class PrivateAdminMiddleware(BaseMiddleware):
    def __init__(self, admin_id: int):
        self.admin_id = admin_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        message = event.message if isinstance(event, CallbackQuery) else event
        chat = getattr(message, "chat", None)
        if (
            not user
            or user.id != self.admin_id
            or not chat
            or chat.type != "private"
            or chat.id != self.admin_id
        ):
            if isinstance(event, CallbackQuery):
                await event.answer()  # No operational information to unauthorized users.
            return None
        return await handler(event, data)


class Commands:
    """Application operations usable without Telegram update objects."""

    def __init__(self, repo: Repository, sender: TelegramSender, sources=None):
        self.repo, self.sender = repo, sender
        self.sources = sources

    async def execute(self, command: str, argument: str = "") -> None:
        if command in ("sources", "addchannel", "removechannel"):
            if self.sources is None:
                await self.sender.send_text("Управление источниками недоступно.")
                return
            if command != "sources":
                try:
                    await self.sources.change_channel(argument, remove=command == "removechannel")
                except ValueError:
                    await self.sender.send_text(f"Формат: /{command} @channel_username")
                    return
            status = await self.sources.status()
            channels = ", ".join(
                "@" + ch if not ch.startswith("-") else ch for ch in status["telegram"]["channels"]
            )
            reader = (
                "подключён"
                if status["telegram"]["account_reader_configured"]
                else "нужна сессия аккаунта; bot token читает только добавленные каналы"
            )
            linkedin = status["linkedin"]
            budget = linkedin["budget"]
            linkedin_ready = linkedin["enabled"] and linkedin["search_key_configured"]
            await self.sender.send_text(
                f"📡 Telegram: {escape(channels) or 'список пуст'}\nЧтение истории: {reader}\n"
                f"Компаний: {len(status['companies'])}\n"
                f"HeadHunter: {'включён' if status['headhunter']['enabled'] else 'выключен'}\n"
                f"LinkedIn через поисковый API: "
                f"{'включён' if linkedin_ready else 'не настроен'}\n"
                f"Brave: {budget['requests_reserved']}/{budget['request_limit']} запросов "
                f"за 31 день; сбор раз в {budget['collection_interval_hours']} ч.\n"
                "Список каналов сохраняется в БД. Настройка сессии — в локальной инструкции."
            )
            return
        if command in ("random", "latest", "best"):
            if command == "random":
                vacancy = await self.repo.random()
                rows = [vacancy] if vacancy else []
            else:
                rows, _ = await self.repo.listing(
                    limit=self.repo.settings.latest_count, sort=command
                )
            if not rows:
                await self.sender.send_text(
                    "Подходящих актуальных вакансий пока нет. Поиск продолжается."
                )
            for vacancy in rows:
                await self.sender.send(vacancy)
                await self.repo.view(vacancy.id, "manual")
            return
        if command in ("pause", "resume"):
            await self.repo.set_setting("notifications_paused", command == "pause")
            text = (
                "Автоуведомления приостановлены. Сбор продолжается."
                if command == "pause"
                else (
                    "Пауза снята. Автоуведомления включены."
                    if self.repo.settings.notifications_enabled
                    else "Пауза снята, но автоуведомления отключены через NOTIFICATIONS_ENABLED."
                )
            )
            await self.sender.send_text(text)
        elif command == "stats":
            stats = await self.repo.stats()
            last_collection = escape(stats["last_successful_collection"] or "ещё не было")
            await self.sender.send_text(
                f"📊 Собрано: {stats['total_collected']}\nПодходящих: {stats['relevant']}\n"
                f"Автоуведомлений доставлено: {stats['notifications_delivered']}\n"
                f"Последний успешный сбор: {last_collection}\n"
                f"Уведомления: {'пауза' if stats['notifications_paused'] else 'включены'}"
            )
        elif command in ("status", "start"):
            stats = await self.repo.stats()
            prefix = (
                "JobRadar — ваш личный поиск IT-вакансий. Команды: /help\n\n"
                if command == "start"
                else ""
            )
            from datetime import datetime, timedelta

            from jobradar.models import utcnow

            heartbeat = stats["worker_heartbeat"]
            alive = heartbeat and utcnow() - datetime.fromisoformat(heartbeat) < timedelta(
                minutes=5
            )
            last_collection = escape(stats["last_successful_collection"] or "ещё не было")
            worker_status = "активен" if alive else "нет свежего сигнала"
            await self.sender.send_text(
                f"{prefix}Бот: работает\nФоновый процесс: {worker_status}\n"
                f"Уведомления: {'пауза' if stats['notifications_paused'] else 'включены'}\n"
                f"Сбор: каждые {self.repo.settings.collection_interval_minutes} мин.\n"
                f"Последний успешный сбор: {last_collection}\n"
                f"Следующее окно: {escape(next_window(self.repo.settings))}",
                menu(),
            )
        else:
            await self.sender.send_text(
                "\n".join(f"/{k} — {v}" for k, v in COMMANDS.items()), menu()
            )


def create_dispatcher(settings: Settings, commands: Commands, channel_ingestor=None) -> Dispatcher:
    dispatcher, router = Dispatcher(), Router()
    middleware = PrivateAdminMiddleware(settings.admin_telegram_id)
    router.message.outer_middleware(middleware)
    router.callback_query.outer_middleware(middleware)

    async def handle_message(message: Message) -> None:
        command = (message.text or "/help").split()[0].split("@")[0].lstrip("/")
        try:
            if command in ("addchannel", "removechannel"):
                parts = (message.text or "").split(maxsplit=1)
                await commands.execute(command, parts[1] if len(parts) > 1 else "")
            else:
                await commands.execute(command)
        except Exception as exc:
            log.error("command_failed error_type=%s", type(exc).__name__)

    async def handle_callback(callback: CallbackQuery) -> None:
        await callback.answer()
        try:
            await commands.execute(callback.data or "help")
        except Exception as exc:
            log.error("callback_failed error_type=%s", type(exc).__name__)

    router.message.register(handle_message, Command(*COMMANDS.keys()))
    router.callback_query.register(handle_callback, F.data.in_(set(COMMANDS)))
    if channel_ingestor is not None:

        async def handle_channel(message: Message) -> None:
            try:
                await channel_ingestor(message)
            except Exception as exc:
                log.error("channel_ingest_failed error_type=%s", type(exc).__name__)

        router.channel_post.register(handle_channel)
        router.edited_channel_post.register(handle_channel)
    dispatcher.include_router(router)
    return dispatcher


async def install_commands(bot: Bot, admin_id: int) -> None:
    await bot.set_my_commands(
        [BotCommand(command=k, description=v) for k, v in COMMANDS.items()],
        scope=BotCommandScopeChat(chat_id=admin_id),
    )
