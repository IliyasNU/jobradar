import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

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
from jobradar.models import Vacancy, utcnow
from jobradar.notifications import DeliveryError
from jobradar.preferences import CATEGORY_LABELS, VacancyFilters
from jobradar.quality import source_home, source_label
from jobradar.repository import Repository
from jobradar.scheduling import next_window
from jobradar.web import LOGIN_TTL_SECONDS, issue_login_token

log = logging.getLogger(__name__)
COMMANDS = {
    "start": "О сервисе",
    "random": "Случайная из непросмотренных",
    "latest": "Свежие непросмотренные вакансии",
    "best": "Лучшие из непросмотренных",
    "search": "Поиск среди новых: /search fastapi",
    "similar": "Новые ниже порога, только для просмотра",
    "history": "Снова показать просмотренные вакансии",
    "filters": "Направления и фильтры вакансий",
    "saved": "Избранное",
    "web": "Веб-версия: ссылка для входа",
    "stats": "Статистика",
    "pause": "Пауза уведомлений",
    "resume": "Включить уведомления",
    "status": "Состояние сервиса",
    "help": "Все команды",
    "sources": "Источники поиска",
    "addchannel": "Добавить канал: /addchannel @name",
    "removechannel": "Убрать канал: /removechannel @name",
}


ACTION = re.compile(r"^(save|hide):([1-9]\d{0,17})$")


def ago(moment: datetime, now: datetime) -> str:
    days = (now - moment).days
    return "сегодня" if days <= 0 else "вчера" if days == 1 else f"{days} дн. назад"


def render_vacancy(
    v: Vacancy,
    *,
    also: list[Vacancy] | None = None,
    tz: ZoneInfo | None = None,
) -> str:
    safe = lambda value, limit: escape(str(value)[:limit])  # noqa: E731
    tz = tz or ZoneInfo("Asia/Almaty")
    now = utcnow()
    lines = ["🚀 <b>JobRadar — вакансия</b>", f"💼 <b>{safe(v.title, 320)}</b>"]
    if v.is_active is False:
        lines.append("⛔ Вакансия закрыта или устарела.")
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
    # Publication comes from the source; discovery is when JobRadar first saw the posting.
    dates = [
        (
            f"📅 Опубликовано: {v.published_at.astimezone(tz):%d.%m.%Y} "
            f"({ago(v.published_at, now)})"
            if v.published_at
            else "📅 Дата публикации не указана источником"
        )
    ]
    if v.collected_at:
        dates.append(f"🔎 Обнаружено JobRadar: {v.collected_at.astimezone(tz):%d.%m.%Y %H:%M}")
    home = source_home(v.source)
    name = safe(source_label(v.source, v.company), 120)
    source = f'<a href="{escape(home)}">{name}</a>' if home else name
    lines.extend(
        [
            f"🎯 {label} совпадение: <b>{v.relevance_score}/100</b>",
            f"✅ {safe(v.matching_reason, 600)}",
            "\n".join(dates),
            f"📡 Источник: {source}",
        ]
    )
    if also:
        links = ", ".join(
            f'<a href="{escape(other.url, quote=True)}">'
            f"{safe(source_label(other.source, other.company), 60)}</a>"
            for other in also
        )
        lines.append(f"🔁 Также опубликовано: {links}")
    return "\n\n".join(lines)


def vacancy_keyboard(v: Vacancy, *, saved: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Открыть вакансию", url=v.url)],
            [
                InlineKeyboardButton(
                    text="★ Убрать из избранного" if saved else "⭐ В избранное",
                    callback_data=f"save:{v.id}",
                ),
                InlineKeyboardButton(text="🙈 Скрыть", callback_data=f"hide:{v.id}"),
            ],
            [InlineKeyboardButton(text="🎲 Ещё вакансия", callback_data="random")],
        ]
    )


def menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⚙️ Направления и фильтры", callback_data="filters")],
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
    def __init__(
        self,
        bot: Bot,
        admin_id: int,
        repo: Repository | None = None,
        timezone: str = "Asia/Almaty",
    ):
        self.bot, self.admin_id, self.repo = bot, admin_id, repo
        self.tz = ZoneInfo(timezone)

    async def send(self, vacancy: Vacancy) -> None:
        also, saved = [], False
        if self.repo is not None:
            also = await self.repo.also_found(vacancy)
            saved = await self.repo.is_saved(vacancy.id)
        await self.send_text(
            render_vacancy(vacancy, also=also, tz=self.tz),
            vacancy_keyboard(vacancy, saved=saved),
        )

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
        self._filter_lock = asyncio.Lock()

    async def execute(self, command: str, argument: str = "") -> None:
        if command == "filters":
            text, keyboard, _ = await self.filter_menu()
            await self.sender.send_text(text, keyboard)
            return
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
            await self.sender.send_text(
                render_sources(status, ZoneInfo(self.repo.settings.timezone))
            )
            return
        if command in ("search", "random", "latest", "best", "history", "similar"):
            async with self.repo.telegram_delivery:
                await self._browse(command, argument)
            return
        if command == "web":
            settings = self.repo.settings
            token = issue_login_token(settings.admin_api_key.get_secret_value())
            link = f"{settings.web_url.rstrip('/')}/#login={token}"
            await self.sender.send_text(
                "🌐 <b>Веб-версия JobRadar</b>\n\n"
                "1. Откройте SSH-туннель к VPS (команда в docs/VPS_STATUS.md).\n"
                "2. Скопируйте ссылку в браузер. Она одноразовая и действует "
                f"{LOGIN_TTL_SECONDS // 60} минут:\n\n<code>{escape(link)}</code>\n\n"
                "Вход сохранится в браузере на 7 дней. Ссылку никому не пересылайте."
            )
            return
        if command == "saved":
            rows = await self.repo.saved(limit=10)
            if not rows:
                await self.sender.send_text("Избранное пусто. Нажмите ⭐ под вакансией.")
            for vacancy in rows:
                await self.sender.send(vacancy)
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
            _, remaining = await self.repo.listing(limit=0, unseen=True)
            last_collection = escape(stats["last_successful_collection"] or "ещё не было")
            await self.sender.send_text(
                f"📊 Собрано: {stats['total_collected']}\nНовых по вашим фильтрам: {remaining}\n"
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

    async def _browse(self, command: str, argument: str) -> None:
        keyword = " ".join(argument.split())[:60] if command == "search" else None
        if keyword is not None and len(keyword) < 2:
            await self.sender.send_text("Формат: /search слово — например, /search fastapi")
            return
        history = command == "history"
        if command == "random":
            vacancy = await self.repo.random()
            rows = [vacancy] if vacancy else []
        else:
            rows, total = await self.repo.listing(
                limit=self.repo.settings.latest_count,
                sort="latest" if command in ("latest", "history") else "best",
                keyword=keyword,
                unseen=not history,
                seen_only=history,
                below_threshold=command == "similar",
            )
            if keyword and rows:
                await self.sender.send_text(
                    f"🔎 «{escape(keyword)}»: найдено {total} новых, показываю {len(rows)} лучших."
                )
        if not rows:
            if history:
                await self.sender.send_text(
                    "По этим фильтрам нет актуальных просмотренных вакансий."
                )
                return
            if command == "similar":
                await self.sender.send_text(
                    "Новых вариантов ниже порога пока нет. Настройки не изменены."
                )
                return
            if keyword:
                await self.sender.send_text(
                    f"По запросу «{escape(keyword)}» новых вакансий пока нет. "
                    "Просмотренные — /history."
                )
                return
            buttons = []
            _, alternatives = await self.repo.listing(limit=0, unseen=True, below_threshold=True)
            if alternatives:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            text=f"Ниже порога ({alternatives})", callback_data="similar"
                        )
                    ]
                )
            buttons.append(
                [
                    InlineKeyboardButton(text="Просмотренные", callback_data="history"),
                    InlineKeyboardButton(text="Фильтры", callback_data="filters"),
                ]
            )
            await self.sender.send_text(
                "Новых вакансий по этим фильтрам пока нет. Поиск продолжается.\n"
                "Повторный просмотр — /history. Настройки рассылки не изменятся.",
                InlineKeyboardMarkup(inline_keyboard=buttons),
            )
            return
        if command == "similar":
            await self.sender.send_text(
                "Новые вакансии ниже порога. Фильтры и рассылка не изменены."
            )
        for vacancy in rows:
            await self.sender.send(vacancy)
            if not history:
                await self.repo.view(vacancy.id, "manual")

    async def filter_menu(self, action: str = "") -> tuple[str, InlineKeyboardMarkup, str]:
        # A callback toggles one field after reading the saved profile. Serialize these
        # operations so two quick taps cannot overwrite one another's changes.
        async with self._filter_lock:
            return await self._filter_menu(action)

    async def _filter_menu(self, action: str = "") -> tuple[str, InlineKeyboardMarkup, str]:
        prefs = await self.repo.preferences()
        values = prefs.model_dump()
        notice = ""
        if action.startswith("category:"):
            category = action.removeprefix("category:")
            if category not in CATEGORY_LABELS:
                raise ValueError("Unknown category")
            selected = list(prefs.categories)
            if category in selected:
                if len(selected) == 1:
                    notice = "Оставьте хотя бы одно направление"
                else:
                    selected.remove(category)
            else:
                selected.append(category)
            values["categories"] = selected
        elif action.startswith("place:"):
            value = action.removeprefix("place:")
            values["place"] = None if value == "all" else value
        elif action == "experience":
            values["no_experience"] = not prefs.no_experience
        elif action.startswith("score:"):
            values["minimum_score"] = int(action.removeprefix("score:"))
        elif action == "reset":
            values = VacancyFilters().model_dump()
        elif action:
            raise ValueError("Unknown filter action")
        if action and not notice:
            prefs = await self.repo.set_preferences(VacancyFilters.model_validate(values))
            notice = "Сохранено для просмотра и уведомлений"
        categories = ", ".join(CATEGORY_LABELS[key] for key in prefs.categories)
        places = {
            None: "Все доступные",
            "astana": "Астана",
            "almaty": "Алматы",
            "kz": "Казахстан",
            "remote": "Удалённо",
        }
        alert_score = max(self.repo.settings.min_relevance_score, prefs.minimum_score)
        text = (
            "⚙️ <b>Направления и фильтры</b>\n\n"
            f"Направления: {escape(categories)}\nГде: {places[prefs.place]}\n"
            f"Без обязательного опыта: {'да' if prefs.no_experience else 'общий профиль'}\n"
            f"Просмотр: от {prefs.minimum_score}; автоуведомления: от {alert_score} баллов.\n\n"
            "Изменения сразу действуют в боте, веб-ленте и рассылке. "
            "Фильтры выбирают уже собранные вакансии и не тратят запросы к источникам."
        )
        rows = [
            [
                InlineKeyboardButton(
                    text=f"{'✅' if key in prefs.categories else '▫️'} {label}",
                    callback_data=f"filter:category:{key}",
                )
            ]
            for key, label in CATEGORY_LABELS.items()
        ]
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text=f"{'✅ ' if prefs.place == key else ''}{label}",
                        callback_data=f"filter:place:{key or 'all'}",
                    )
                    for key, label in list(places.items())[:3]
                ],
                [
                    InlineKeyboardButton(
                        text=f"{'✅ ' if prefs.place == key else ''}{places[key]}",
                        callback_data=f"filter:place:{key}",
                    )
                    for key in ("kz", "remote")
                ],
                [
                    InlineKeyboardButton(
                        text=f"{'✅' if prefs.no_experience else '▫️'} Без опыта",
                        callback_data="filter:experience",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"{'✅ ' if prefs.minimum_score == n else ''}От {n}",
                        callback_data=f"filter:score:{n}",
                    )
                    for n in (55, 70, 85)
                ],
                [InlineKeyboardButton(text="Сбросить фильтры", callback_data="filter:reset")],
                [InlineKeyboardButton(text="⭐ Показать новые вакансии", callback_data="best")],
            ]
        )
        return text, InlineKeyboardMarkup(inline_keyboard=rows), notice

    async def act(self, action: str, vacancy_id: int) -> tuple[str, bool | None]:
        """Handle a vacancy button; returns the toast text and the new saved state."""
        try:
            if action == "save":
                saved = await self.repo.toggle_saved(vacancy_id)
                return ("⭐ Сохранено" if saved else "Убрано из избранного"), saved
            await self.repo.hide(vacancy_id)
            return "🙈 Скрыто: больше не покажу эту вакансию", None
        except LookupError:
            return "Вакансия уже удалена из базы", None


STATUS_ICONS = {"ok": "✅", "partial": "⚠️", "failed": "❌", "cooldown": "⏳", "not_due": "💤"}


def render_sources(status: dict, tz: ZoneInfo) -> str:
    def when(value: str | None) -> str:
        if not value:
            return "—"
        try:
            return f"{datetime.fromisoformat(value).astimezone(tz):%d.%m %H:%M}"
        except ValueError:
            return "—"

    channels = ", ".join(
        "@" + ch if not ch.startswith("-") else ch for ch in status["telegram"]["channels"]
    )
    reader = (
        "подключено"
        if status["telegram"]["account_reader_configured"]
        else "нужна сессия аккаунта; bot token читает только добавленные каналы"
    )
    linkedin = status["linkedin"]
    budget = linkedin["budget"]
    linkedin_ready = linkedin["enabled"] and linkedin["search_key_configured"]
    lines = [
        "📡 <b>Источники</b>",
        f"Telegram-каналы: {escape(channels) or 'список пуст'}\nЧтение истории: {reader}",
        f"HeadHunter: {'включён' if status['headhunter']['enabled'] else 'выключен'}",
        f"LinkedIn через поисковый API: {'включён' if linkedin_ready else 'не настроен'}; "
        f"Brave: {budget['requests_reserved']}/{budget['request_limit']} запросов за 31 день, "
        f"сбор раз в {budget['collection_interval_hours']} ч.",
        "",
        "<b>Диагностика</b> (попытка · успех · получено/свежих/новых подходящих · след.):",
    ]
    health = status.get("health") or {}
    rejected = Counter()
    for entry in health.values():
        rejected.update(entry.get("rejected", {}))
    if rejected:
        lines.insert(-1, "<b>Частые причины отсева за последний опрос каждого источника</b>")
        for reason, count in rejected.most_common(3):
            lines.insert(-1, f"• {escape(reason)} — {count}")
        lines.insert(-1, "")
    companies = {f"{c['kind']}:{c['board']}": c["company"] for c in status.get("companies", [])}
    for source, entry in sorted(health.items(), key=lambda item: item[0]):
        icon = STATUS_ICONS.get(entry.get("status"), "•")
        next_at = entry.get("next_attempt_at")
        name = escape(source_label(source, companies.get(source)))
        line = (
            f"{icon} {name}: {when(entry.get('last_attempt_at'))} · "
            f"{when(entry.get('last_success_at'))} · "
            f"{entry.get('fetched', entry.get('collected', 0))}/{entry.get('collected', 0)}/"
            f"{entry.get('new_matching', 0)} · "
            f"след. {when(next_at) if next_at else 'в ближайший сбор'}"
        )
        if entry.get("status") in ("failed", "cooldown") and entry.get("last_error"):
            line += f"\n    ↳ {escape(str(entry['last_error'])[:120])}"
        lines.append(line)
    if not health:
        lines.append("Сбор ещё не выполнялся.")
    lines.append("\nКаналы: /addchannel @name, /removechannel @name.")
    text = "\n".join(lines)
    return text if len(text) <= 4000 else text[:3990] + "\n…"


def create_dispatcher(settings: Settings, commands: Commands, channel_ingestor=None) -> Dispatcher:
    dispatcher, router = Dispatcher(), Router()
    middleware = PrivateAdminMiddleware(settings.admin_telegram_id)
    router.message.outer_middleware(middleware)
    router.callback_query.outer_middleware(middleware)

    async def handle_message(message: Message) -> None:
        command = (message.text or "/help").split()[0].split("@")[0].lstrip("/")
        try:
            if command in ("addchannel", "removechannel", "search"):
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

    async def handle_filter(callback: CallbackQuery) -> None:
        try:
            text, keyboard, notice = await commands.filter_menu(
                (callback.data or "").removeprefix("filter:")
            )
            await callback.answer(notice)
            if isinstance(callback.message, Message):
                try:
                    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
                except TelegramBadRequest as exc:
                    if "message is not modified" not in str(exc).lower():
                        raise
        except ValueError:
            await callback.answer("Не удалось применить фильтр", show_alert=True)
        except Exception as exc:
            log.error("filter_failed error_type=%s", type(exc).__name__)

    async def handle_action(callback: CallbackQuery) -> None:
        match = ACTION.fullmatch(callback.data or "")
        try:
            text, saved = await commands.act(match.group(1), int(match.group(2)))
            await callback.answer(text)
            message = callback.message
            if match.group(1) == "hide" and isinstance(message, Message):
                await message.delete()
            elif saved is not None and isinstance(message, Message) and message.reply_markup:
                rows = message.reply_markup.inline_keyboard
                rows[1][0] = InlineKeyboardButton(
                    text="★ Убрать из избранного" if saved else "⭐ В избранное",
                    callback_data=callback.data,
                )
                await message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
                )
        except Exception as exc:
            log.error("action_failed error_type=%s", type(exc).__name__)

    router.message.register(handle_message, Command(*COMMANDS.keys()))
    router.callback_query.register(handle_callback, F.data.in_(set(COMMANDS)))
    router.callback_query.register(handle_action, F.data.regexp(ACTION))
    router.callback_query.register(handle_filter, F.data.startswith("filter:"))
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
