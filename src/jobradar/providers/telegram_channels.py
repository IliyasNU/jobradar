"""Read explicitly configured Telegram channels with an existing user session.

The Bot API parser is also reusable for allowlisted channel_post updates. This module
never joins a channel, prompts for login, or sends Telegram messages.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from jobradar.config import Settings
from jobradar.providers.hh import CooldownStore, ProviderCooldown, ProviderError
from jobradar.quality import detect_location, worldwide_remote
from jobradar.roles import is_target_data_role
from jobradar.schemas import NormalizedVacancy

log = logging.getLogger(__name__)
CHANNEL_MARK = 1_000_000_000_000
USERNAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{4,31}\Z")
ROLE = re.compile(
    r"\b(?:backend|back.end|developer|engineer|programmer|full.?stack)\b|"
    r"разработчик|инженер|программист|бэкенд|бекенд",
    re.I,
)
# Explicitly labelled role lines are stronger evidence than the first line naming a role.
LABELLED_ROLE = re.compile(
    r"^\W*(?:вакансия|позиция|должность|position|role|job title|vacancy|требуется|ищем)"
    r"\s*[:—–-]\s*(.+)$",
    re.I,
)
COMPANY_LINE = re.compile(r"^\W*(?:компания|company|работодатель|employer)\s*[:—–-]\s*(.+)$", re.I)
INTRO = re.compile(r"^\W*(?:мы\b|we\b|наша|our\b|о компании|about us)", re.I)


def channel_reference(value: str | int) -> str | int:
    """Validate a configured channel, never treat arbitrary URLs as API endpoints."""
    if isinstance(value, int) or (isinstance(value, str) and value.startswith("-")):
        try:
            chat_id = int(value)
        except ValueError:
            raise ValueError("Telegram channel ID must be numeric") from None
        if chat_id >= -CHANNEL_MARK:
            raise ValueError("Telegram channel ID must be a marked -100... ID")
        return chat_id
    if not isinstance(value, str):
        raise ValueError("Telegram channel must be a username or marked channel ID")
    if value.startswith("https://"):
        parsed = urlparse(value)
        if parsed.hostname != "t.me" or parsed.query or parsed.fragment:
            raise ValueError("Use an exact https://t.me/channel link")
        value = parsed.path.strip("/")
    value = value.lstrip("@")
    if not USERNAME.fullmatch(value):
        raise ValueError("Use a Telegram channel username, not an invite or post URL")
    return value.lower()


def _marked_id(entity: Any) -> int:
    value = getattr(entity, "id", None)
    if not isinstance(value, int):
        raise ProviderError("Telegram channel entity has no numeric ID")
    return value if value < -CHANNEL_MARK else -CHANNEL_MARK - value


def pick_title(lines: list[str]) -> str | None:
    """Choose the line that names the role, preferring explicit labels over prose."""

    def with_level(index: int, role: str) -> str:
        if index and re.fullmatch(
            r"(?:intern(?:ship)?|trainee|стаж[её]р|стажировка|junior|младший)[: ]*",
            lines[index - 1],
            re.I,
        ):
            return f"{lines[index - 1]} {role}"
        return role

    for index, line in enumerate(lines[:20]):
        labelled = LABELLED_ROLE.match(line)
        # A concrete job title outweighs incidental mentions of a developer in benefits.
        if labelled and re.match(r"^\W*(?:должность|job title)\b", line, re.I):
            return with_level(index, labelled.group(1).strip())
        if labelled and (ROLE.search(labelled.group(1)) or is_target_data_role(labelled.group(1))):
            return with_level(index, labelled.group(1).strip())
    candidates = [line for line in lines[:30] if ROLE.search(line) or is_target_data_role(line)]
    if not candidates:
        return None
    concise = [line for line in candidates if len(line) <= 120 and not INTRO.match(line)]
    chosen = (concise or candidates)[0]
    return with_level(lines.index(chosen), chosen)


def normalize_channel_post(message: Any) -> NormalizedVacancy | None:
    """Extract only explicit job data; returns None for non-jobs or absent geography.

    Supports aiogram Message and Telethon messages with a resolved .chat entity.
    Parent callers must authorize channel IDs before invoking this parser.
    """
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()[:100_000]
    lines = [line.strip(" \t#*•–—-📌🚀💼") for line in text.splitlines() if line.strip()]
    title = pick_title(lines)
    if not title:
        return None
    # Bot/API text already contains real message text, so no HTML stripping is needed.
    location, country = detect_location(text)
    if location is None and worldwide_remote(text):
        location = "Worldwide remote"
    if location is None:
        return None
    company = next(
        (m.group(1).strip()[:200] for line in lines[:15] if (m := COMPANY_LINE.match(line))),
        None,
    )
    chat = getattr(message, "chat", None)
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None and chat is not None:
        raw_id = getattr(chat, "id", None)
        if isinstance(raw_id, int):
            chat_id = raw_id if raw_id < -CHANNEL_MARK else -CHANNEL_MARK - raw_id
    message_id = getattr(message, "message_id", None) or getattr(message, "id", None)
    date = getattr(message, "date", None)
    if (
        not isinstance(chat_id, int)
        or chat_id >= -CHANNEL_MARK
        or not isinstance(message_id, int)
        or message_id <= 0
        or not isinstance(date, datetime)
        or date.tzinfo is None
    ):
        return None
    username = getattr(chat, "username", None)
    if isinstance(username, str) and USERNAME.fullmatch(username):
        url = f"https://t.me/{username}/{message_id}"
    else:
        url = f"https://t.me/c/{-chat_id - CHANNEL_MARK}/{message_id}"
    return NormalizedVacancy(
        source="telegram",
        external_id=f"{chat_id}:{message_id}",
        title=title[:1000],
        company=company or None,
        location=location,
        country=country,
        description=text,
        url=url,
        published_at=date.astimezone(UTC),
        # Only an explicitly labelled company line is used; salary/experience stay unknown.
    )


class TelegramChannelProvider:
    source = "telegram"

    def __init__(
        self,
        settings: Settings,
        channels: list[str | int],
        client_factory: Callable[[], Any] | None = None,
        cooldown_store: CooldownStore | None = None,
        session_guard: Callable[[], Any] | None = None,
    ):
        self.settings = settings
        # Async context manager yielding a falsy value when another process holds the session.
        self.session_guard = session_guard
        self.channels = list(dict.fromkeys(channel_reference(channel) for channel in channels))
        self.client_factory = client_factory
        self.cooldown_store = cooldown_store
        self.retry_at: datetime | None = None
        self.errors: dict[str, str] = {}
        self.channel_results: dict[str, dict[str, Any]] = {}

    def _new_client(self) -> Any:
        if self.client_factory is not None:
            return self.client_factory()
        api_id = getattr(self.settings, "telegram_api_id", None)
        api_hash = getattr(self.settings, "telegram_api_hash", None)
        session = getattr(self.settings, "telegram_session", None)
        if not api_id or not api_hash or not session:
            raise ProviderError("Telegram channel scanning requires an existing user session")
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
        except ImportError:
            raise ProviderError("Install the telegram-source optional dependency") from None
        try:
            return TelegramClient(
                StringSession(session.get_secret_value()),
                api_id,
                api_hash.get_secret_value(),
                timeout=self.settings.http_timeout_seconds,
                request_retries=1,
                connection_retries=1,
                flood_sleep_threshold=0,
                receive_updates=False,
            )
        except (ValueError, TypeError):
            raise ProviderError("Invalid Telegram channel session configuration") from None

    async def _check_cooldown(self) -> None:
        if self.cooldown_store:
            saved = await self.cooldown_store.setting("telegram_source_retry_until")
            if saved:
                self.retry_at = datetime.fromisoformat(saved)
        if self.retry_at and self.retry_at > datetime.now(UTC):
            raise ProviderCooldown(self.retry_at)

    async def _handle_error(self, exc: Exception) -> None:
        # Lazy imports keep Bot API parsing usable without installing Telethon.
        # Telethon v1 FloodWaitError stores the full Telegram cooldown in .seconds.
        if type(exc).__name__ in {"FloodWaitError", "FloodWait", "FloodPremiumWaitError"}:
            seconds = getattr(exc, "seconds", None)
            if isinstance(seconds, int) and seconds > 0:
                self.retry_at = datetime.now(UTC) + timedelta(seconds=seconds)
                if self.cooldown_store:
                    await self.cooldown_store.set_setting(
                        "telegram_source_retry_until",
                        self.retry_at.isoformat(),
                    )
                raise ProviderCooldown(self.retry_at, "Telegram flood wait") from None
        if isinstance(exc, ProviderError):
            raise exc
        raise ProviderError(f"Telegram channel request failed: {type(exc).__name__}") from None

    @asynccontextmanager
    async def _connected(self) -> AsyncIterator[Any]:
        await self._check_cooldown()
        if self.session_guard is None:
            async with self._client() as client:
                yield client
            return
        async with self.session_guard() as owned:
            if not owned:
                # Two simultaneous connections with one auth key can invalidate the session.
                raise ProviderCooldown(
                    datetime.now(UTC) + timedelta(minutes=2), "Telegram session busy"
                )
            async with self._client() as client:
                yield client

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[Any]:
        client = self._new_client()
        try:
            await asyncio.wait_for(client.connect(), timeout=self.settings.http_timeout_seconds)
            if not await asyncio.wait_for(
                client.is_user_authorized(),
                timeout=self.settings.http_timeout_seconds,
            ):
                raise ProviderError(
                    "Telegram user session is unauthorized; run session setup manually"
                )
            yield client
        except Exception as exc:
            await self._handle_error(exc)
        finally:
            try:
                await asyncio.wait_for(
                    client.disconnect(), timeout=self.settings.http_timeout_seconds
                )
            except Exception as exc:
                log.warning("telegram_source_disconnect_failed error_type=%s", type(exc).__name__)

    async def _entity(self, client: Any, channel: str | int) -> Any:
        try:
            entity = await asyncio.wait_for(
                client.get_entity(channel),
                timeout=self.settings.http_timeout_seconds,
            )
        except ValueError:
            if not isinstance(channel, int):
                raise
            # StringSession omits persistent entity caching. Resolve a private channel's
            # access_hash from existing dialogs, without joining or reading other chats.
            dialogs = await asyncio.wait_for(
                client.get_dialogs(limit=200),
                timeout=self.settings.http_timeout_seconds,
            )
            entity = next(
                (
                    dialog.entity
                    for dialog in dialogs
                    if getattr(getattr(dialog, "entity", None), "broadcast", False)
                    and _marked_id(dialog.entity) == channel
                ),
                None,
            )
            if entity is None:
                raise ProviderError(
                    "Configured private Telegram channel is not accessible"
                ) from None
        # Telegram channel entities have broadcast/megagroup; reject user chats and groups.
        if not getattr(entity, "broadcast", False):
            raise ProviderError("Configured Telegram source must be a broadcast channel")
        return entity

    @staticmethod
    def _post(message: Any, entity: Any) -> Any:
        return SimpleNamespace(
            text=getattr(message, "text", None) or getattr(message, "message", None),
            caption=getattr(message, "caption", None),
            date=getattr(message, "date", None),
            message_id=getattr(message, "id", None) or getattr(message, "message_id", None),
            chat=SimpleNamespace(id=_marked_id(entity), username=getattr(entity, "username", None)),
        )

    async def collect(self) -> AsyncIterator[NormalizedVacancy]:
        self.errors = {}
        self.channel_results = {}
        if not self.channels:
            return
        cutoff = datetime.now(UTC) - timedelta(days=self.settings.vacancy_max_age_days)
        completed = 0
        async with self._connected() as client:
            for channel in self.channels:
                count = 0
                try:
                    async for vacancy in self._collect_channel(client, channel, cutoff):
                        count += 1
                        yield vacancy
                except Exception as exc:
                    # Flood limits apply to the whole Telegram account; stop immediately.
                    # A removed/inaccessible channel must not hide other configured sources.
                    try:
                        await self._handle_error(exc)
                    except ProviderCooldown:
                        raise
                    except ProviderError:
                        self.errors[str(channel)] = type(exc).__name__
                        self.channel_results[str(channel)] = {
                            "status": "failed",
                            "collected": count,
                            "error_type": type(exc).__name__,
                        }
                        log.warning(
                            "telegram_channel_failed channel=%s error_type=%s",
                            channel,
                            type(exc).__name__,
                        )
                        continue
                completed += 1
                self.channel_results[str(channel)] = {"status": "ok", "collected": count}
            if not completed:
                raise ProviderError("No configured Telegram channels completed successfully")

    async def _collect_channel(
        self,
        client: Any,
        channel: str | int,
        cutoff: datetime,
    ) -> AsyncIterator[NormalizedVacancy]:
        entity = await self._entity(client, channel)
        # Bounded history read; newest first and stop as soon as the age limit is reached.
        iterator = client.iter_messages(entity, limit=100).__aiter__()
        while True:
            try:
                message = await asyncio.wait_for(
                    anext(iterator),
                    timeout=self.settings.http_timeout_seconds,
                )
            except StopAsyncIteration:
                break
            date = getattr(message, "date", None)
            if isinstance(date, datetime) and date.tzinfo and date < cutoff:
                break
            vacancy = normalize_channel_post(self._post(message, entity))
            if vacancy and vacancy.published_at >= cutoff:
                yield vacancy

    async def refresh(self, external_id: str) -> NormalizedVacancy | None:
        match = re.fullmatch(r"(-\d{13,}):([1-9]\d*)", external_id)
        if not match:
            raise ProviderError("Invalid Telegram vacancy ID")
        chat_id, message_id = map(int, match.groups())
        if chat_id >= -CHANNEL_MARK:
            raise ProviderError("Invalid Telegram channel ID")
        async with self._connected() as client:
            # Resolve allowlisted sources, never trust an arbitrary stored ID to authorize reads.
            resolution_failed = False
            for channel in self.channels:
                try:
                    entity = await self._entity(client, channel)
                except Exception as exc:
                    try:
                        await self._handle_error(exc)
                    except ProviderCooldown:
                        raise
                    except ProviderError:
                        resolution_failed = True
                        continue
                if _marked_id(entity) != chat_id:
                    continue
                message = await asyncio.wait_for(
                    client.get_messages(entity, ids=message_id),
                    timeout=self.settings.http_timeout_seconds,
                )
                return normalize_channel_post(self._post(message, entity)) if message else None
            if resolution_failed:
                raise ProviderError("Could not resolve configured Telegram channels")
        raise ProviderError("Telegram channel is not configured")
