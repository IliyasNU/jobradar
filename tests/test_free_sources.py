import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from jobradar.experience import accepts_no_work_experience
from jobradar.matching import Matcher
from jobradar.preferences import vacancy_category
from jobradar.providers.hh import ProviderError
from jobradar.providers.youngjunior import HOME, YoungJuniorProvider
from jobradar.quality import detect_location, non_vacancy_reason, source_home
from jobradar.search import SearchConfig
from jobradar.sources import YoungJuniorFeed


def posting(number="123", city="Астана", **kwargs):
    job = {
        "@type": "JobPosting",
        "identifier": {"value": number},
        "title": "Junior Python Developer",
        "datePosted": datetime.now(UTC).isoformat(),
        "jobLocation": {"address": {"addressLocality": city, "addressCountry": "RU"}},
        "description": "<b>Python</b> and FastAPI",
        "hiringOrganization": {"name": "Team"},
        "experienceRequirements": {"monthsOfExperience": 12},
        **kwargs,
    }
    return f'<script type="application/ld+json">{json.dumps(job)}</script>'.encode()


def feed(client, settings):
    return YoungJuniorProvider(
        client, settings, YoungJuniorFeed(kind="youngjunior"), sleep=AsyncMock()
    )


async def test_two_city_listings_are_bounded_and_cannot_supply_arbitrary_urls(settings):
    calls = []

    def handle(request):
        assert request.url.host == "youngjunior.ru" and request.url.scheme == "https"
        path = request.url.path
        calls.append(path)
        if path.startswith("/location/"):
            city = 100 if path.endswith("astana") else 200
            html = (
                '<a href="https://other.example/python/jobs/100">Developer Python</a>'
                '<a href="/api/jobs/100?evil">Python</a>'
                '<a href="/python/jobs/1">Senior Python</a>'
                '<a href="/sales/jobs/2">Sales</a>'
            )
            return httpx.Response(
                200,
                text=html
                + "".join(
                    f'<a href="/python/jobs/{n}"><b>Junior Python</b></a>'
                    for n in range(city, city + 12)
                ),
            )
        number = path.split("/")[-1]
        if number in ("100", "200"):
            return httpx.Response(404)
        return httpx.Response(
            200, content=posting(number, "Астана" if number.startswith("1") else "Алматы")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = feed(client, settings)
        rows = [row async for row in provider.collect()]
        assert len(calls) == 14 and len(rows) == 10
        assert {row.location for row in rows} == {"Астана", "Алматы"}
        assert await provider.refresh("/python/jobs/100") is None
        with pytest.raises(ProviderError):
            await provider.refresh("//example.com/python/jobs/1")
    item = rows[0]
    assert item.country == "Kazakhstan" and item.description == "Python and FastAPI"
    assert str(item.url) == HOME + "/python/jobs/101" and source_home(item.source) == HOME
    assert not accepts_no_work_experience(item.title, item.experience_requirement, item.description)
    assert provider.strict_interval and not provider.complete_snapshot
    with pytest.raises(ValidationError):
        YoungJuniorFeed(kind="youngjunior", interval_hours=1)


async def test_no_false_city_no_expired_or_fabricated_dates(settings):
    async with httpx.AsyncClient() as client:
        provider = feed(client, settings)
        path = "/python/jobs/123"
        assert provider.normalize((path, posting(city="Москва"))) is None
        past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        assert provider.normalize((path, posting(validThrough=past))) is None
        for body in (posting(datePosted=None), posting(number="7"), b"no structured data"):
            with pytest.raises(ProviderError):
                provider.normalize((path, body))


@pytest.mark.parametrize(
    "title,category",
    [
        ("Data Analytics Intern", "data_analyst"),
        ("BI Analyst Intern", "data_analyst"),
        ("Стажёр по анализу данных", "data_analyst"),
        ("Data Engineering Internship", "data_engineering"),
        ("Стажёр инженер по данным", "data_engineering"),
    ],
)
def test_entry_data_titles_without_python(settings, vacancy, title, category):
    row = vacancy.model_copy(
        update={
            "title": title,
            "description": "SQL, Spark, Kafka, ETL, Power BI, Excel",
            "experience_requirement": None,
            "skills": [],
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(row)
    assert vacancy_category(title) == category
    assert match.eligible and match.score >= settings.storage_min_score and "SQL" in match.skills


def test_context_required_for_regional_cities_and_internship_digests():
    assert detect_location("Город: Шымкент") == ("Шымкент", "Kazakhstan")
    assert detect_location("Location: Karaganda") == ("Karaganda", "Kazakhstan")
    assert detect_location("Клиенты из Караганды") == (None, None)
    assert detect_location("Город: Москва\nНаши офисы в Караганда")[1] is None
    assert non_vacancy_reason(
        "Junior Python", "Подборка стажировок\nPython Москва\nQA Алматы", "telegram"
    )
