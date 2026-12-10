from unittest.mock import AsyncMock

import httpx
import pytest

from jobradar.models import utcnow
from jobradar.providers.hh import HeadHunterProvider, ProviderCooldown, ProviderError, retry_delay
from jobradar.search import SearchConfig


def raw_vacancy(id="1001"):
    return {
        "id": id,
        "name": "Junior Python Backend Developer",
        "area": {"id": "160", "name": "Астана"},
        "employer": {"name": "Test Employer"},
        "salary": None,
        "experience": {"id": "noExperience", "name": "Нет опыта"},
        "description": "<p>Python &amp; FastAPI</p>",
        "key_skills": [{"name": "Python"}],
        "alternate_url": f"https://hh.kz/vacancy/{id}",
        "published_at": utcnow().isoformat(),
        "archived": False,
        "work_format": [{"id": "REMOTE", "name": "Удалённо"}],
    }


def provider(settings, handler, pages=10):
    settings.hh_max_pages = pages
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    value = HeadHunterProvider(
        client, settings, SearchConfig(queries=["Python"]), sleep=AsyncMock()
    )
    value.kz_areas = {"159", "160"}
    return value


async def test_pagination_normalization_and_dedup(settings):
    pages = []

    def handler(request):
        if request.url.path == "/vacancies":
            page = int(request.url.params["page"])
            pages.append(page)
            assert request.url.params.get_list("experience") == ["noExperience", "between1And3"]
            assert request.url.params["area"] == "159"
            assert "date_from" in request.url.params
            ids = ["1001"] if page == 0 else ["1001", "1002"]
            return httpx.Response(
                200, json={"items": [{"id": i} for i in ids], "pages": 2, "page": page, "found": 3}
            )
        return httpx.Response(200, json=raw_vacancy(request.url.path.split("/")[-1]))

    value = provider(settings, handler)
    async with value.client:
        rows = [v async for v in value.collect()]
    assert pages == [0, 1] and len(rows) == 2
    assert rows[0].country == "Kazakhstan"
    assert rows[0].description == "Python & FastAPI"
    assert rows[0].salary_from is None


async def test_empty_result(settings):
    value = provider(
        settings,
        lambda _: httpx.Response(
            200,
            json={
                "items": [],
                "pages": 0,
                "page": 0,
                "found": 0,
            },
        ),
    )
    async with value.client:
        assert [v async for v in value.collect()] == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={}),
        httpx.Response(200, json={"items": "invalid"}),
        httpx.Response(200, text="not json"),
        httpx.Response(403),
        httpx.Response(
            200, json={"items": [{"id": "../secret"}], "pages": 1, "page": 0, "found": 1}
        ),
    ],
)
async def test_invalid_search_responses(settings, response):
    value = provider(settings, lambda _: response)
    async with value.client:
        with pytest.raises(ProviderError):
            _ = [v async for v in value.collect()]


async def test_timeout_bounded(settings):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("test", request=request)

    value = provider(settings, handler)
    async with value.client:
        with pytest.raises(ProviderError, match="transport"):
            await value.request("/vacancies")
    assert calls == settings.http_attempts


async def test_rate_limit_and_retry_after(settings):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return (
            httpx.Response(429, headers={"Retry-After": "4"})
            if calls == 1
            else (httpx.Response(200, json={"ok": True}))
        )

    value = provider(settings, handler)
    async with value.client:
        assert await value.request("/vacancies") == {"ok": True}
    value.sleep.assert_any_await(4)
    assert calls == 2


async def test_area_tree_and_archived(settings):
    def handler(request):
        if request.url.path == "/areas/159":
            return httpx.Response(200, json={"id": "159", "areas": [{"id": "160", "areas": []}]})
        return httpx.Response(200, json={**raw_vacancy(), "archived": True})

    value = provider(settings, handler)
    value.kz_areas = None
    async with value.client:
        assert await value.refresh("1001") is None
    assert value.kz_areas == {"159", "160"}


async def test_invalid_detail(settings):
    value = provider(settings, lambda _: httpx.Response(200, json={"id": "1001"}))
    async with value.client:
        with pytest.raises(ProviderError, match="invalid vacancy"):
            await value.refresh("1001")


async def test_not_found_detail(settings):
    value = provider(settings, lambda _: httpx.Response(404))
    async with value.client:
        assert await value.refresh("1001") is None


def test_full_numeric_and_http_date_retry_after():
    from datetime import timedelta
    from email.utils import format_datetime

    assert retry_delay("600", 0) == 600
    assert retry_delay(format_datetime(utcnow() + timedelta(seconds=600)), 0) >= 598


async def test_long_cooldown_persisted_across_provider_instances(settings):
    from types import SimpleNamespace

    saved = {}

    async def save(key, value):
        saved[key] = value

    store = SimpleNamespace(
        setting=AsyncMock(side_effect=lambda key: saved.get(key)),
        set_setting=AsyncMock(side_effect=save),
    )
    handler = AsyncMock(return_value=httpx.Response(429, headers={"Retry-After": "600"}))
    first = provider(settings, handler)
    first.cooldown_store = store
    async with first.client:
        with pytest.raises(ProviderCooldown):
            await first.request("/vacancies")
    assert handler.await_count == 1
    second = provider(settings, handler)
    second.cooldown_store = store
    async with second.client:
        with pytest.raises(ProviderCooldown):
            await second.request("/vacancies")
    assert handler.await_count == 1  # Even a restarted/different process respects the saved time.
