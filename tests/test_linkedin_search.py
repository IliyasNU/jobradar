from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from jobradar.providers.hh import ProviderError
from jobradar.providers.linkedin_search import (
    BRAVE_ENDPOINT,
    COOLDOWN_KEY,
    LinkedInSearchCooldown,
    LinkedInSearchProvider,
    canonical_job_url,
)


def result(job_id="123456", **overrides):
    return {
        "title": "Junior Python Backend Developer — Astana, Kazakhstan | LinkedIn",
        "url": f"https://kz.linkedin.com/jobs/view/python-backend-at-company-{job_id}?tracking=abc",
        "description": "Python and FastAPI. Remote from Kazakhstan. Original indexed excerpt.",
        **overrides,
    }


def page(results=None, more=False):
    return {"query": {"more_results_available": more}, "web": {"results": results or []}}


def provider(settings, handler, queries=None, cooldown_store=None, **kwargs):
    settings.brave_search_api_key = SecretStr("unit-test-api-key")
    kwargs.setdefault("max_pages", 3)
    kwargs.setdefault(
        "budget",
        SimpleNamespace(
            reserve_request=AsyncMock(return_value=None),
            claim_collection=AsyncMock(return_value=None),
        ),
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return LinkedInSearchProvider(
        client,
        settings,
        queries or ["Python junior Kazakhstan"],
        cooldown_store,
        sleep=AsyncMock(),
        **kwargs,
    )


async def test_collect_queries_pagination_dedup_and_no_linkedin_requests(settings):
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url).startswith(BRAVE_ENDPOINT)
        assert request.url.host == "api.search.brave.com"
        assert request.headers["X-Subscription-Token"] == "unit-test-api-key"
        assert request.url.params["q"].startswith("site:linkedin.com/jobs/view/ ")
        assert request.url.params["count"] == "20"
        assert request.url.params["freshness"] == "pw"
        assert request.url.params["text_decorations"] == "false"
        offset = int(request.url.params["offset"])
        rows = [result()] if offset == 0 else [result(), result("654321")]
        return httpx.Response(200, json=page(rows, more=offset == 0))

    value = provider(settings, handler, queries=["Python Kazakhstan", "Intern Astana"])
    async with value.client:
        rows = [v async for v in value.collect()]
    assert [r.external_id for r in rows] == ["123456", "654321"]
    assert [r.url.params["offset"] for r in requests] == ["0", "1", "0", "1"]


async def test_normalization_does_not_invent_company_skills_or_publication(settings):
    raw = result(
        title="<strong>Python Backend Intern</strong>",
        description="<b>Remote</b> from Astana, Kazakhstan. Python &amp; PostgreSQL.",
        age="1 day ago",
        page_age="2026-12-09T00:00:00",
        extra_snippets=["Mentorship for junior developers."],
    )
    value = provider(settings, lambda _: httpx.Response(200, json=page([raw])))
    async with value.client:
        rows = [v async for v in value.collect()]
    row = rows[0]
    assert row.source == "linkedin_search" and row.external_id == "123456"
    assert str(row.url) == "https://www.linkedin.com/jobs/view/123456/"
    assert row.title == "Python Backend Intern"
    assert row.company is None and row.skills == [] and row.published_at is None
    assert row.salary_from is None and row.experience_requirement is None
    assert row.location == "Astana" and row.country == "Kazakhstan"
    assert row.employment_format == "Remote"
    assert "Python & PostgreSQL" in row.description
    assert "Индексированный фрагмент" in row.description
    assert "не подтверждены" in row.description


@pytest.mark.parametrize(
    "title,snippet,location,country,remote",
    [
        ("Python Intern", "Global software company", None, None, False),
        ("Python Intern — Алматы", "Разработка API", "Almaty", None, False),
        ("Python Intern", "Hiring in Kazakhstan", "Kazakhstan", "Kazakhstan", False),
        ("Python Intern", "Remote", None, None, True),
        ("Python Intern", "Not remote; office in London", None, None, False),
    ],
)
async def test_only_explicit_geography_and_remote(
    settings, title, snippet, location, country, remote
):
    value = provider(
        settings,
        lambda _: httpx.Response(
            200,
            json=page(
                [
                    result(title=title, description=snippet),
                ]
            ),
        ),
    )
    async with value.client:
        row = [v async for v in value.collect()][0]
    assert row.location == location and row.country == country
    assert bool(row.employment_format) is remote


@pytest.mark.parametrize(
    "url,job_id",
    [
        ("https://linkedin.com/jobs/view/12345", "12345"),
        ("https://www.linkedin.com/jobs/view/python-backend-12345/", "12345"),
        ("https://kz.linkedin.com/jobs/view/python-backend-12345?trk=search", "12345"),
        ("https://linkedin.com:443/jobs/view/12345/", "12345"),
        ("https://linkedin.com.evil.example/jobs/view/12345", None),
        ("https://evil-linkedin.com/jobs/view/12345", None),
        ("http://linkedin.com/jobs/view/12345", None),
        ("https://user:password@linkedin.com/jobs/view/12345", None),
        ("https://linkedin.com:8443/jobs/view/12345", None),
        ("https://linkedin.com/jobs/search/?currentJobId=12345", None),
        ("https://linkedin.com/jobs/view/python-intern/", None),
        ("https://linkedin.com/jobs/view/12345/extra", None),
    ],
)
def test_canonical_url_validation(url, job_id):
    parsed = canonical_job_url(url)
    assert (parsed[0] if parsed else None) == job_id


async def test_invalid_result_urls_skipped_without_fetching(settings):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=page([result(url="https://example.com/jobs/view/12345")]))

    value = provider(settings, handler)
    async with value.client:
        assert [v async for v in value.collect()] == []
    assert len(calls) == 1 and calls[0].url.host == "api.search.brave.com"


async def test_refresh_requires_matching_job_url_and_keeps_date_unknown(settings):
    def handler(request):
        assert request.url.params["q"] == 'site:linkedin.com/jobs/view/ "123456"'
        assert "freshness" not in request.url.params
        return httpx.Response(200, json=page([result("654321"), result()]))

    value = provider(settings, handler)
    async with value.client:
        row = await value.refresh("123456")
    assert row.external_id == "123456" and row.published_at is None


async def test_refresh_missing_index_result_is_not_a_closed_job(settings):
    value = provider(settings, lambda _: httpx.Response(200, json=page([result("654321")])))
    async with value.client:
        with pytest.raises(ProviderError, match="status unknown"):
            await value.refresh("123456")


async def test_refresh_rejects_invalid_identifier_before_http(settings):
    handler = MockHTTP()
    value = provider(settings, handler)
    async with value.client:
        with pytest.raises(ProviderError, match="identifier"):
            await value.refresh("../../other")
    assert handler.calls == 0


class MockHTTP:
    def __init__(self, response=None):
        self.response = response or httpx.Response(200, json=page())
        self.calls = 0

    def __call__(self, request):
        self.calls += 1
        return self.response


async def test_empty_result_without_web_section(settings):
    value = provider(settings, lambda _: httpx.Response(200, json={"query": {}}))
    async with value.client:
        assert [v async for v in value.collect()] == []


async def test_maximum_three_pages(settings):
    calls = []

    def handler(request):
        offset = int(request.url.params["offset"])
        calls.append(offset)
        return httpx.Response(200, json=page([result(str(offset + 1))], more=True))

    value = provider(settings, handler)
    async with value.client:
        assert len([v async for v in value.collect()]) == 3
    assert calls == [0, 1, 2]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"query": {}, "web": {"results": "invalid"}},
        {"query": {}, "web": {"results": [{"title": "Missing URL"}]}},
    ],
)
async def test_invalid_api_response(settings, payload):
    value = provider(settings, lambda _: httpx.Response(200, json=payload))
    async with value.client:
        with pytest.raises(ProviderError, match="invalid response"):
            _ = [v async for v in value.collect()]


async def test_invalid_json_sanitized(settings):
    value = provider(settings, lambda _: httpx.Response(200, text="secret-upstream-body"))
    async with value.client:
        with pytest.raises(ProviderError, match="invalid response") as exc:
            _ = [v async for v in value.collect()]
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("status", [401, 403, 302])
async def test_terminal_auth_errors_and_no_redirect_key_leak(settings, status):
    handler = MockHTTP(httpx.Response(status, headers={"Location": "https://linkedin.com/"}))
    value = provider(settings, handler)
    async with value.client:
        with pytest.raises(ProviderError, match=f"HTTP {status}"):
            _ = [v async for v in value.collect()]
    assert handler.calls == 1


async def test_missing_key_issues_no_request(settings):
    handler = MockHTTP()
    value = provider(settings, handler)
    settings.brave_search_api_key = None
    async with value.client:
        with pytest.raises(ProviderError, match="not configured"):
            _ = [v async for v in value.collect()]
    assert handler.calls == 0


@pytest.mark.parametrize("kind", ["timeout", "server_error"])
async def test_bounded_attempts(settings, kind):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if kind == "timeout":
            raise httpx.ReadTimeout("upstream body must not leak", request=request)
        return httpx.Response(503)

    value = provider(settings, handler)
    async with value.client:
        with pytest.raises(ProviderError):
            _ = [v async for v in value.collect()]
    assert calls == settings.http_attempts


@pytest.mark.parametrize("as_http_date", [False, True])
async def test_rate_limit_full_delay_persisted_across_instances(settings, as_http_date):
    retry_after = (
        format_datetime(datetime.now(UTC) + timedelta(seconds=600)) if as_http_date else "600"
    )
    state = {}

    async def get(key, default=None):
        return state.get(key, default)

    async def put(key, value):
        state[key] = value

    store = SimpleNamespace(setting=get, set_setting=put)
    handler = MockHTTP(httpx.Response(429, headers={"Retry-After": retry_after}))
    value = provider(settings, handler, cooldown_store=store)
    async with value.client:
        with pytest.raises(LinkedInSearchCooldown) as exc:
            _ = [v async for v in value.collect()]
    assert exc.value.retry_at > datetime.now(UTC) + timedelta(seconds=590)
    assert COOLDOWN_KEY in state and handler.calls == 1
    restarted = provider(settings, handler, cooldown_store=store)
    async with restarted.client:
        with pytest.raises(LinkedInSearchCooldown):
            _ = [v async for v in restarted.collect()]
    assert handler.calls == 1


async def test_custom_freshness_is_index_filter_not_publication(settings):
    settings.vacancy_max_age_days = 3

    def handler(request):
        today = datetime.now(UTC).date()
        assert request.url.params["freshness"] == (
            f"{(today - timedelta(days=3)).isoformat()}to{today.isoformat()}"
        )
        return httpx.Response(200, json=page([result()]))

    value = provider(settings, handler)
    async with value.client:
        row = [v async for v in value.collect()][0]
    assert row.published_at is None


async def test_collection_not_due_does_not_spend_requests(settings):
    handler = MockHTTP()
    value = provider(settings, handler)
    value.budget.claim_collection.return_value = datetime.now(UTC) + timedelta(hours=24)
    async with value.client:
        assert [v async for v in value.collect()] == []
    assert handler.calls == 0
    value.budget.reserve_request.assert_not_awaited()


async def test_budget_counts_every_retry_then_blocks_http(settings):
    handler = MockHTTP(httpx.Response(503))
    value = provider(settings, handler)
    retry_at = datetime.now(UTC) + timedelta(days=31)
    value.budget.reserve_request.side_effect = [None, None, retry_at]
    async with value.client:
        with pytest.raises(LinkedInSearchCooldown) as exc:
            _ = [v async for v in value.collect()]
    assert handler.calls == 2 and exc.value.retry_at == retry_at
    assert value.budget.reserve_request.await_count == 3


async def test_refresh_shares_collection_request_budget(settings):
    handler = MockHTTP(httpx.Response(200, json=page([result()])))
    value = provider(settings, handler)
    retry_at = datetime.now(UTC) + timedelta(days=31)
    value.budget.reserve_request.side_effect = [None, retry_at]
    async with value.client:
        assert len([v async for v in value.collect()]) == 1
        with pytest.raises(LinkedInSearchCooldown):
            await value.refresh("123456")
    assert handler.calls == 1


async def test_budget_database_failure_blocks_http(settings):
    handler = MockHTTP()
    value = provider(settings, handler)
    value.budget.reserve_request.side_effect = RuntimeError("database unavailable")
    async with value.client:
        with pytest.raises(RuntimeError):
            await value.refresh("123456")
    assert handler.calls == 0


async def test_missing_budget_fails_closed(settings):
    handler = MockHTTP()
    value = provider(settings, handler, budget=None)
    async with value.client:
        with pytest.raises(ProviderError, match="persistent request budget"):
            _ = [v async for v in value.collect()]
        with pytest.raises(ProviderError, match="persistent request budget"):
            await value.refresh("123456")
    assert handler.calls == 0


async def test_production_default_uses_one_page(settings):
    handler = MockHTTP(httpx.Response(200, json=page([result()], more=True)))
    value = provider(settings, handler, max_pages=None)
    async with value.client:
        assert len([v async for v in value.collect()]) == 1
    assert handler.calls == 1
