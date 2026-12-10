from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from jobradar.providers.ats import ATSProvider
from jobradar.providers.hh import ProviderCooldown, ProviderError


def greenhouse():
    return {
        "id": 123,
        "internal_job_id": 456,
        "title": "Junior Python Backend Developer",
        "updated_at": "2026-11-20T10:00:00Z",
        "location": {"name": "Astana, Kazakhstan"},
        "absolute_url": "https://boards.greenhouse.io/example/jobs/123",
        "content": "&lt;p&gt;Develop Python &amp;amp; FastAPI APIs.&lt;/p&gt;",
    }


def lever(id="12345678-1234-1234-1234-123456789abc"):
    return {
        "id": id,
        "text": "Python Backend Intern",
        "categories": {
            "location": "Astana",
            "allLocations": ["Astana", "Almaty"],
            "commitment": "Intern",
        },
        "country": "KZ",
        "descriptionPlain": "Develop Python services.",
        "lists": [{"text": "Requirements", "content": "<li>FastAPI and PostgreSQL</li>"}],
        "additionalPlain": "Mentorship provided.",
        "workplaceType": "hybrid",
        "hostedUrl": f"https://jobs.lever.co/example/{id}",
        "createdAt": 1_700_000_000_000,
        "salaryRange": {"min": 10000, "max": 20000, "currency": "USD", "interval": "per-year"},
    }


def ashby(id="12345678-1234-1234-1234-123456789abc"):
    return {
        "title": "Junior Python Backend Engineer",
        "location": "Astana",
        "secondaryLocations": [{"location": "Almaty", "address": {"addressCountry": "KZ"}}],
        "address": {"postalAddress": {"addressCountry": "KZ"}},
        "descriptionPlain": "Python, FastAPI, PostgreSQL; remote from Kazakhstan.",
        "isRemote": True,
        "workplaceType": "Remote",
        "employmentType": "FullTime",
        "publishedAt": "2026-11-20T10:00:00+00:00",
        "isListed": True,
        "jobUrl": f"https://jobs.ashbyhq.com/example/{id}",
    }


def provider(settings, kind, handler, **kwargs):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ATSProvider(
        client, settings, kind, "example", "Example Company", sleep=AsyncMock(), **kwargs
    )


async def test_greenhouse_normalization_no_fake_publication(settings):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "boards-api.greenhouse.io"
        return httpx.Response(200, json={"jobs": [greenhouse(), greenhouse()]})

    source = provider(settings, "greenhouse", handle)
    async with source.client:
        rows = [row async for row in source.collect()]
    assert len(rows) == 1 and rows[0].source == "greenhouse:example"
    assert rows[0].published_at is None
    assert rows[0].description == "Develop Python & FastAPI APIs."
    assert rows[0].company == "Example Company"
    assert requests[0].url.params["content"] == "true"


async def test_greenhouse_refresh_real_publication(settings):
    source = provider(
        settings,
        "greenhouse",
        lambda request: httpx.Response(
            200,
            json={
                **greenhouse(),
                "first_published": "2026-11-19T15:00:00Z",
            },
        ),
    )
    async with source.client:
        row = await source.refresh("123")
    assert row.published_at == datetime(2026, 11, 19, 15, tzinfo=UTC)


async def test_lever_pagination_description_and_salary_period(settings):
    requested_skips = []

    def handle(request):
        assert request.url.host == "api.lever.co"
        requested_skips.append(request.url.params["skip"])
        rows = (
            [lever(str(i)) for i in range(100)]
            if request.url.params["skip"] == "0"
            else [lever("101")]
        )
        return httpx.Response(200, json=rows)

    source = provider(settings, "lever", handle)
    async with source.client:
        rows = [row async for row in source.collect()]
    assert len(rows) == 101 and requested_skips == ["0", "100"]
    assert rows[0].published_at is None  # createdAt is not a documented publication timestamp.
    assert rows[0].country == "Kazakhstan"
    assert rows[0].location == "Astana; Almaty"
    assert "Requirements: FastAPI and PostgreSQL" in rows[0].description
    assert "per-year" in rows[0].description
    assert rows[0].salary_from is None
    assert rows[0].employment_format == "hybrid, Intern"


async def test_ashby_locations_listed_and_id_from_url(settings):
    source = provider(
        settings,
        "ashby",
        lambda request: httpx.Response(
            200,
            json={
                "jobs": [ashby(), {**ashby("hidden"), "isListed": False}],
            },
        ),
    )
    async with source.client:
        rows = [row async for row in source.collect()]
        found = await source.refresh(rows[0].external_id)
        missing = await source.refresh("not-listed")
    assert len(rows) == 1 and found.external_id == "12345678-1234-1234-1234-123456789abc"
    assert rows[0].country == "Kazakhstan" and "Almaty, Kazakhstan" in rows[0].location
    assert rows[0].employment_format == "Remote, FullTime"
    assert rows[0].published_at == datetime(2026, 11, 20, 10, tzinfo=UTC)
    assert missing is None


@pytest.mark.parametrize("kind", ["greenhouse", "lever", "ashby"])
async def test_empty_board(settings, kind):
    source = provider(
        settings, kind, lambda _: httpx.Response(200, json=[] if kind == "lever" else {"jobs": []})
    )
    async with source.client:
        assert [row async for row in source.collect()] == []


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("greenhouse", {}),
        ("greenhouse", {"jobs": "wrong"}),
        ("ashby", {"jobs": [None]}),
        ("lever", {}),
        ("lever", ["wrong"]),
        ("greenhouse", {"jobs": [{"id": 1}]}),
    ],
)
async def test_invalid_board_payload(settings, kind, payload):
    source = provider(settings, kind, lambda _: httpx.Response(200, json=payload))
    async with source.client:
        with pytest.raises(ProviderError):
            _ = [row async for row in source.collect()]


@pytest.mark.parametrize("kind", ["greenhouse", "lever"])
async def test_refresh_missing(settings, kind):
    source = provider(settings, kind, lambda _: httpx.Response(404))
    async with source.client:
        assert await source.refresh("123") is None


async def test_missing_board_is_a_provider_error(settings):
    source = provider(settings, "ashby", lambda _: httpx.Response(404))
    async with source.client:
        with pytest.raises(ProviderError, match="404"):
            _ = [row async for row in source.collect()]


async def test_greenhouse_talent_pool_not_a_vacancy(settings):
    prospect = {**greenhouse(), "internal_job_id": None}
    source = provider(
        settings,
        "greenhouse",
        lambda request: httpx.Response(
            200, json={"jobs": [prospect]} if request.url.path.endswith("/jobs") else prospect
        ),
    )
    async with source.client:
        assert [row async for row in source.collect()] == []
        assert await source.refresh("123") is None


async def test_timeout_bounded(settings):
    calls = 0

    def fail(request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("test", request=request)

    source = provider(settings, "lever", fail)
    async with source.client:
        with pytest.raises(ProviderError, match="transport"):
            _ = [row async for row in source.collect()]
    assert calls == settings.http_attempts


async def test_short_429_retry(settings):
    calls = 0

    def response(request):
        nonlocal calls
        calls += 1
        return (
            httpx.Response(429, headers={"Retry-After": "4"})
            if calls == 1
            else httpx.Response(200, json=[])
        )

    source = provider(settings, "lever", response)
    async with source.client:
        assert [row async for row in source.collect()] == []
    source.sleep.assert_any_await(4)
    assert calls == 2


async def test_long_retry_after_is_not_shortened_and_survives_new_instance(settings):
    store = type(
        "Store", (), {"setting": AsyncMock(return_value=None), "set_setting": AsyncMock()}
    )()
    source = provider(
        settings,
        "lever",
        lambda _: httpx.Response(429, headers={"Retry-After": "600"}),
        cooldown_store=store,
    )
    async with source.client:
        with pytest.raises(ProviderCooldown) as error:
            _ = [row async for row in source.collect()]
    assert error.value.retry_at > datetime.now(UTC) + timedelta(seconds=590)
    assert all(call.args[0] != 600 for call in source.sleep.await_args_list)
    store.setting.return_value = store.set_setting.await_args.args[1]
    handler = AsyncMock()
    restarted = provider(settings, "lever", handler, cooldown_store=store)
    async with restarted.client:
        with pytest.raises(ProviderCooldown):
            _ = [row async for row in restarted.collect()]
    handler.assert_not_awaited()


@pytest.mark.parametrize("board", ["../secret", "https://example.org", "x/y", "x?key=y", "x" * 40])
def test_board_cannot_control_request_host_or_path(settings, board):
    with pytest.raises(ValueError):
        ATSProvider(None, settings, "greenhouse", board, "Example")


async def test_no_redirect_or_hh_token_forwarding(settings):
    settings.hh_access_token = "test-secret-never-forwarded"
    calls = []

    def response(request):
        calls.append(request)
        assert "authorization" not in request.headers
        return httpx.Response(302, headers={"Location": "https://example.org/private"})

    source = provider(settings, "lever", response)
    async with source.client:
        with pytest.raises(ProviderError, match="302"):
            _ = [row async for row in source.collect()]
    assert len(calls) == 1
