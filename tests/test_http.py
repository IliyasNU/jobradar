from unittest.mock import AsyncMock

import httpx
import pytest

from jobradar.providers.hh import ProviderCooldown, ProviderError
from jobradar.providers.http import SourceHttp


class Store:
    def __init__(self):
        self.saved = {}

    async def setting(self, key, default=None):
        return self.saved.get(key, default)

    async def set_setting(self, key, value):
        self.saved[key] = value


def http(settings, handler, store=None, **update):
    settings = settings.model_copy(update=update)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SourceHttp(
        client, settings, "example", "Example", sleep=AsyncMock(), cooldown_store=store
    )


async def test_declared_and_streamed_size_limits(settings):
    big = b"x" * 200_000
    declared = http(
        settings,
        lambda request: httpx.Response(200, content=big),
        source_max_response_bytes=100_000,
    )
    with pytest.raises(ProviderError, match="size limit"):
        await declared.get("https://example.com/a")

    async def chunks():
        for _ in range(2):
            yield b"x" * 60_000

    def streamed(request):
        # No Content-Length: the body is counted while streaming.
        return httpx.Response(200, content=chunks())

    with pytest.raises(ProviderError, match="size limit"):
        await http(settings, streamed, source_max_response_bytes=100_000).get("https://e.com")


@pytest.mark.parametrize("status", [301, 302, 401, 403])
async def test_redirects_and_access_denials_are_terminal(settings, status):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://elsewhere.example/"})

    with pytest.raises(ProviderError, match=str(status)):
        await http(settings, handle).get("https://example.com/a")
    assert len(calls) == 1  # No retry, no redirect following, no bypass.


async def test_long_retry_after_persists_cooldown_and_blocks_next_call(settings):
    store, calls = Store(), []

    def handle(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    source = http(settings, handle, store)
    with pytest.raises(ProviderCooldown):
        await source.get("https://example.com/a")
    assert "provider_retry_until:example" in store.saved
    again = http(settings, handle, store)
    with pytest.raises(ProviderCooldown):
        await again.get("https://example.com/a")
    assert len(calls) == 1  # The persisted cooldown prevented the second request.


async def test_transient_5xx_retries_then_succeeds(settings):
    responses = iter([httpx.Response(503), httpx.Response(200, json={"ok": True})])
    source = http(settings, lambda request: next(responses))
    assert await source.get_json("https://example.com/a") == {"ok": True}


async def test_missing_and_invalid_json(settings):
    assert (
        await http(settings, lambda r: httpx.Response(410)).get("https://e.com", missing_ok=True)
        is None
    )
    with pytest.raises(ProviderError, match="HTTP 404"):
        await http(settings, lambda r: httpx.Response(404)).get("https://e.com")
    with pytest.raises(ProviderError, match="invalid JSON"):
        await http(settings, lambda r: httpx.Response(200, text="<html>")).get_json("https://e.com")
