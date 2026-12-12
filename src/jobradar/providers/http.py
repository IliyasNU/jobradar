"""Polite, bounded HTTP access shared by public company and aggregator sources.

Every request is sequential, rate-limited, size-capped and never follows redirects.
429/5xx responses honour Retry-After; a long cooldown is persisted so other processes
and later runs do not hammer the source. 403/CAPTCHA/auth responses are terminal.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from jobradar.config import Settings
from jobradar.providers.hh import CooldownStore, ProviderCooldown, ProviderError, retry_delay

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchResult:
    status: int
    body: bytes
    headers: httpx.Headers

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError:
            raise ProviderError("Source returned invalid JSON") from None


class SourceHttp:
    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        source: str,
        label: str,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        cooldown_store: CooldownStore | None = None,
        interval_seconds: float = 1.0,
    ):
        self.client, self.settings, self.source, self.label = client, settings, source, label
        self.sleep, self.cooldown_store = sleep, cooldown_store
        self.interval_seconds = interval_seconds
        self.retry_at: datetime | None = None
        self.key = f"provider_retry_until:{source}"
        # ETag/Last-Modified per URL for conditional requests (kept for the process lifetime).
        self.validators: dict[str, dict[str, str]] = {}

    async def check_cooldown(self) -> None:
        if self.cooldown_store:
            saved = await self.cooldown_store.setting(self.key)
            if saved:
                try:
                    parsed = datetime.fromisoformat(saved)
                except (TypeError, ValueError):
                    raise ProviderError(f"{self.label} invalid persisted cooldown") from None
                if parsed.tzinfo is None:
                    raise ProviderError(f"{self.label} invalid persisted cooldown")
                self.retry_at = max(self.retry_at, parsed) if self.retry_at else parsed
        if self.retry_at and self.retry_at > datetime.now(UTC):
            raise ProviderCooldown(self.retry_at)

    async def _defer(self, delay: float) -> datetime:
        self.retry_at = datetime.now(UTC) + timedelta(seconds=delay)
        if self.cooldown_store:
            await self.cooldown_store.set_setting(self.key, self.retry_at.isoformat())
        return self.retry_at

    async def _read(self, response: httpx.Response) -> bytes:
        limit = self.settings.source_max_response_bytes
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise ProviderError(f"{self.label} response exceeds size limit")
        chunks, size = [], 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > limit:
                raise ProviderError(f"{self.label} response exceeds size limit")
            chunks.append(chunk)
        return b"".join(chunks)

    async def get(
        self,
        url: str,
        *,
        params: Any = None,
        accept: str = "application/json",
        missing_ok: bool = False,
        conditional: bool = False,
    ) -> FetchResult | None:
        """GET with retries. conditional=True sends saved validators; 304 means unchanged."""
        await self.check_cooldown()
        headers = {"Accept": accept, "User-Agent": self.settings.source_user_agent}
        cache_key = f"{url}?{params!r}"
        if conditional:
            headers.update(self.validators.get(cache_key, {}))
        attempts = self.settings.http_attempts
        for attempt in range(attempts):
            await self.sleep(self.interval_seconds)
            delay: float | None = None
            try:
                async with self.client.stream(
                    "GET",
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.settings.http_timeout_seconds,
                    follow_redirects=False,
                ) as response:
                    status = response.status_code
                    if status == 429 or status >= 500:
                        header = response.headers.get("Retry-After")
                        delay = retry_delay(header, attempt)
                        if status == 429 or header:
                            retry_at = await self._defer(delay)
                            if delay > 60 or attempt + 1 >= attempts:
                                raise ProviderCooldown(retry_at)
                        if attempt + 1 >= attempts:
                            raise ProviderError(f"{self.label} temporary HTTP {status}")
                        log.warning("source_retry source=%s status=%s", self.source, status)
                    elif missing_ok and status in (404, 410):
                        return None
                    elif status == 304 and conditional and cache_key in self.validators:
                        return FetchResult(status, b"", response.headers)
                    elif not 200 <= status < 300:
                        # Redirects, 403, CAPTCHA and auth errors are terminal: no bypass.
                        raise ProviderError(f"{self.label} HTTP {status}")
                    else:
                        body = await self._read(response)
                        if conditional:
                            saved = {
                                name: response.headers[header]
                                for name, header in (
                                    ("If-None-Match", "ETag"),
                                    ("If-Modified-Since", "Last-Modified"),
                                )
                                if response.headers.get(header)
                            }
                            if saved:
                                self.validators[cache_key] = saved
                            else:
                                self.validators.pop(cache_key, None)
                        return FetchResult(status, body, response.headers)
            except httpx.TransportError:
                if attempt + 1 >= attempts:
                    raise ProviderError(f"{self.label} transport failure") from None
                delay = retry_delay(None, attempt)
            # Wait outside the response context so the connection is released.
            await self.sleep(delay)
        raise ProviderError(f"{self.label} attempts exhausted")

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        result = await self.get(url, **kwargs)
        return None if result is None else result.json()
