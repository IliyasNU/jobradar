from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from jobradar.matching import Matcher
from jobradar.providers.feeds import (
    STORED,
    HimalayasProvider,
    JobicyProvider,
    RssProvider,
    parse_feed,
)
from jobradar.providers.hh import ProviderError
from jobradar.search import SearchConfig
from jobradar.sources import HimalayasFeed, JobicyFeed, RssFeed

FUTURE = int((datetime.now(UTC) + timedelta(days=20)).timestamp())


def himalayas_job(**update):
    job = {
        "title": "Junior Software Developer - Observability",
        "excerpt": "Build observability tooling in Python.",
        "companyName": "Canonical",
        "companySlug": "canonical",
        "employmentType": "Full Time",
        "minSalary": None,
        "maxSalary": None,
        "seniority": ["Entry-level"],
        "currency": "USD",
        "locationRestrictions": ["Kazakhstan", "Germany"],
        "description": "<p>Python, REST APIs, PostgreSQL and Docker. Remote.</p>",
        "pubDate": 1796167736,
        "expiryDate": FUTURE,
        "applicationLink": (
            "https://himalayas.app/companies/canonical/jobs/junior-software-developer?utm_source=api"
        ),
        "guid": "https://himalayas.app/companies/canonical/jobs/junior-software-developer",
    }
    job.update(update)
    return job


def jobicy_job(**update):
    job = {
        "id": 159374,
        "url": "https://jobicy.com/jobs/159374-sdk-engineer-python",
        "jobTitle": "SDK Engineer - Python",
        "companyName": "Supabase",
        "jobIndustry": ["Software Engineering"],
        "jobType": ["Full-Time"],
        "jobGeo": "Anywhere",
        "jobLevel": "Any",
        "jobExcerpt": "Postgres development platform.",
        "jobDescription": "<p>Python SDK, REST APIs, PostgreSQL.</p>",
        "pubDate": "2026-12-07T04:04:43+00:00",
    }
    job.update(update)
    return job


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def himalayas(settings, handler, **feed):
    config = HimalayasFeed(
        kind="himalayas", searches=feed.pop("searches", [{"q": "python"}]), **feed
    )
    return HimalayasProvider(client(handler), settings, config, sleep=AsyncMock())


async def test_himalayas_maps_real_fields_and_never_uses_update_time_as_publication(settings):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"jobs": [himalayas_job(), himalayas_job()]})

    source = himalayas(settings, handle, searches=[{"q": "python", "seniority": "Entry-level"}])
    rows = [row async for row in source.collect()]
    assert len(rows) == 1
    row = rows[0]
    assert row.source == "himalayas"
    assert row.external_id == "canonical/junior-software-developer"
    # Terms require the applicationLink for every apply action.
    assert str(row.url).startswith("https://himalayas.app/companies/canonical/jobs/")
    assert "utm_source=api" in str(row.url)
    assert row.published_at is None  # pubDate is Himalayas' update time.
    assert row.country == "Kazakhstan" and row.location == "Remote (Kazakhstan, Germany)"
    assert row.experience_requirement == "Entry-level"
    assert row.salary_from is None and "Salary" not in row.description
    params = requests[0].url.params
    assert params["country"] == "KZ" and params["sort"] == "recent"
    assert params["seniority"] == "Entry-level" and params["page"] == "1"
    assert requests[0].headers["User-Agent"].startswith("JobRadar/")


@pytest.mark.parametrize(
    "update,kept",
    [
        ({"locationRestrictions": []}, True),
        ({"locationRestrictions": ["Germany", "Poland"]}, False),
        ({"expiryDate": 1_600_000_000}, False),
    ],
)
async def test_himalayas_requires_kazakhstan_eligibility_and_open_posting(settings, update, kept):
    source = himalayas(
        settings, lambda request: httpx.Response(200, json={"jobs": [himalayas_job(**update)]})
    )
    rows = [row async for row in source.collect()]
    assert bool(rows) is kept
    if kept:
        assert rows[0].location == "Remote, worldwide" and rows[0].country is None


async def test_himalayas_salary_keeps_source_period_without_conversion(settings):
    job = himalayas_job(minSalary=1200, maxSalary=1500, salaryPeriod="monthly")
    source = himalayas(settings, lambda request: httpx.Response(200, json={"jobs": [job]}))
    [row] = [row async for row in source.collect()]
    assert "Salary (monthly): 1200 – 1500 USD" in row.description
    assert row.salary_from is None  # Period is not comparable with other sources.


async def test_himalayas_rejects_foreign_links(settings):
    job = himalayas_job(applicationLink="https://evil.example/apply")
    source = himalayas(settings, lambda request: httpx.Response(200, json={"jobs": [job]}))
    with pytest.raises(ProviderError, match="invalid job"):
        _ = [row async for row in source.collect()]


async def test_himalayas_pagination_stops_on_short_page(settings):
    pages = []

    def handle(request):
        pages.append(int(request.url.params["page"]))
        jobs = [
            himalayas_job(guid=f"https://himalayas.app/companies/c/jobs/job-{pages[-1]}-{i}")
            for i in range(20 if pages[-1] == 1 else 3)
        ]
        return httpx.Response(200, json={"jobs": jobs})

    source = himalayas(settings, handle, max_pages=3)
    rows = [row async for row in source.collect()]
    assert pages == [1, 2] and len(rows) == 23


@pytest.mark.parametrize("status", [404, 410])
async def test_himalayas_refresh_closed_posting(settings, status):
    def handle(request):
        assert request.url.path == "/jobs/api/companies/canonical/jobs/junior-software-developer"
        return httpx.Response(status)

    source = himalayas(settings, handle)
    assert await source.refresh("canonical/junior-software-developer") is None


async def test_himalayas_refresh_existing_and_invalid_id(settings):
    source = himalayas(settings, lambda request: httpx.Response(200, json={"job": himalayas_job()}))
    row = await source.refresh("canonical/junior-software-developer")
    assert row.external_id == "canonical/junior-software-developer"
    with pytest.raises(ProviderError, match="identifier"):
        await source.refresh("../../etc/passwd")


def jobicy(settings, handler, **feed):
    config = JobicyFeed(kind="jobicy", **feed)
    return JobicyProvider(client(handler), settings, config, sleep=AsyncMock())


async def test_jobicy_maps_publication_and_worldwide_geo(settings):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(
            200, json={"success": True, "hasMore": False, "jobs": [jobicy_job(), jobicy_job()]}
        )

    source = jobicy(settings, handle, industries=["engineering", "data-science"])
    [row] = [row async for row in source.collect()]
    assert row.source == "jobicy" and row.external_id == "159374"
    assert row.published_at == datetime(2026, 12, 7, 4, 4, 43, tzinfo=UTC)
    assert row.location == "Remote, worldwide (anywhere)"
    assert row.experience_requirement is None  # "Any" is not a level requirement.
    assert row.employment_format == "Remote, Full-Time"
    assert str(row.url) == "https://jobicy.com/jobs/159374-sdk-engineer-python"
    params = requests[0].url.params
    assert params["geo"] == "anywhere" and params["industry"] == "engineering,data-science"


async def test_jobicy_follows_cursor_with_bound(settings):
    calls = []

    def handle(request):
        calls.append(request.url.params.get("cursor"))
        return httpx.Response(
            200,
            json={
                "hasMore": True,
                "nextCursor": f"c{len(calls)}",
                "jobs": [jobicy_job(id=len(calls))],
            },
        )

    rows = [row async for row in jobicy(settings, handle).collect()]
    assert calls == [None, "c1", "c2"] and len(rows) == 3


async def test_jobicy_refresh_missing_job(settings):
    def handle(request):
        assert request.url.params["jobId"] == "159374"
        return httpx.Response(200, json={"success": False, "error": "Job not found."})

    assert await jobicy(settings, handle).refresh("159374") is None
    with pytest.raises(ProviderError):
        await jobicy(settings, handle).refresh("1 OR 1=1")


HABR = (Path(__file__).parent / "fixtures/habr_career.rss").read_bytes()


def rss(settings, handler, **feed):
    config = RssFeed(
        kind="rss",
        name=feed.pop("name", "habr_career"),
        format=feed.pop("format", "habr_career"),
        urls=feed.pop("urls", ["https://career.habr.com/vacancies/rss?city_id=682&type=all"]),
        **feed,
    )
    return RssProvider(client(handler), settings, config, sleep=AsyncMock())


async def test_habr_career_feed_parses_structured_summary(settings):
    source = rss(settings, lambda request: httpx.Response(200, content=HABR))
    rows = [row async for row in source.collect()]
    assert [row.external_id for row in rows] == ["1000170885", "1000170886"]
    row = rows[0]
    assert row.source == "rss:habr_career"
    assert row.title == "Junior Python разработчик (FastAPI)"
    assert row.company == "Example KZ"
    assert row.location == "Алматы, Казахстан; Астана (Нур-Султан), Казахстан"
    assert row.country == "Kazakhstan"
    assert (row.salary_from, row.salary_to, row.salary_currency) == (
        Decimal(300000),
        Decimal(450000),
        "KZT",
    )
    assert row.employment_format == "Можно удалённо"
    assert row.experience_requirement == "Junior"
    assert row.skills == ["Python", "FastAPI", "PostgreSQL", "C#"]
    assert row.published_at == datetime(2026, 12, 10, 7, 38, 30, tzinfo=UTC)
    other = rows[1]
    assert other.location is None and other.country is None  # Not stated: not invented.
    assert (other.salary_from, other.salary_to, other.salary_currency) == (
        Decimal(75000),
        None,
        "RUR",
    )


async def test_habr_kazakhstan_junior_is_eligible_and_moscow_is_not(settings):
    source = rss(settings, lambda request: httpx.Response(200, content=HABR))
    rows = [row async for row in source.collect()]
    matcher = Matcher(settings, SearchConfig())
    assert matcher.evaluate(rows[0]).eligible
    assert not matcher.evaluate(rows[1]).eligible


def test_feed_parser_refuses_dtd_and_entities():
    bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel/></rss>'
    with pytest.raises(ProviderError, match="DTD"):
        parse_feed(bomb)
    with pytest.raises(ProviderError, match="well-formed"):
        parse_feed(b"<rss><channel>")
    with pytest.raises(ProviderError, match="Unsupported"):
        parse_feed(b"<html/>")


async def test_generic_atom_feed_uses_published_not_updated(settings):
    atom = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Junior Python Developer</title>
<link rel="alternate" href="https://jobs.example.kz/python-1"/>
<id>tag:example.kz,2026:python-1</id>
<updated>2026-12-10T10:00:00Z</updated>
<content>Python FastAPI internship in Astana, Kazakhstan.</content></entry>
<entry><title>Backend Intern</title>
<link href="https://jobs.example.kz/backend-2"/>
<id>backend-2</id>
<published>2026-12-09T08:00:00Z</published>
<summary>Location: Almaty</summary></entry>
</feed>"""
    source = rss(
        settings,
        lambda request: httpx.Response(200, content=atom),
        name="example_jobs",
        format="generic",
        urls=["https://jobs.example.kz/feed.atom"],
        company="Example",
    )
    rows = [row async for row in source.collect()]
    assert rows[0].published_at is None  # <updated> is an edit time.
    assert rows[0].location == "Astana" and rows[0].country == "Kazakhstan"
    assert len(rows[0].external_id) == 40  # Unsafe guid is hashed, not truncated.
    assert rows[1].published_at == datetime(2026, 12, 9, 8, tzinfo=UTC)
    assert rows[1].external_id == "backend-2" and rows[1].company == "Example"


async def test_rss_refresh_semantics(settings):
    def handle(request):
        if request.url.path.endswith("/1000170885"):
            return httpx.Response(404)
        return httpx.Response(200, text="<html>vacancy</html>")

    source = rss(settings, handle)
    assert await source.refresh("1000170885") is None  # Removed on Habr.
    assert await source.refresh("1000170886") is STORED
    generic = rss(
        settings,
        handle,
        name="example_jobs",
        format="generic",
        urls=["https://jobs.example.kz/feed.xml"],
    )
    assert await generic.refresh("anything") is STORED  # Absence from a feed proves nothing.


async def test_rss_rejects_insecure_links(settings):
    feed = HABR.replace(
        b"https://career.habr.com/vacancies/1000170885", b"http://career.habr.com/x"
    )
    source = rss(settings, lambda request: httpx.Response(200, content=feed))
    rows = [row async for row in source.collect()]
    # The insecure item is skipped; the valid item of the same feed is still collected.
    assert rows and all(str(row.url).startswith("https://") for row in rows)
    assert all("/x" not in str(row.url) for row in rows)


async def test_rss_fails_when_every_item_is_invalid(settings):
    feed = HABR.replace(b"https://career.habr.com/vacancies/", b"http://career.habr.com/v/")
    source = rss(settings, lambda request: httpx.Response(200, content=feed))
    with pytest.raises(ProviderError, match="invalid item"):
        _ = [row async for row in source.collect()]
