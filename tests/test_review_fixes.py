"""Regressions for the December 2026 review: experience evidence, geography, non-vacancies,
queue safety, source isolation and request budgets."""

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select, text, update

from jobradar.experience import accepts_no_work_experience
from jobradar.matching import Matcher, location_score
from jobradar.models import CollectionRun, Notification, Vacancy, utcnow
from jobradar.providers.ats import ATSProvider
from jobradar.providers.hh import ProviderCooldown, ProviderError
from jobradar.providers.http import SourceHttp
from jobradar.providers.registry import ProviderRegistry
from jobradar.providers.telegram_channels import TelegramChannelProvider, normalize_channel_post
from jobradar.quality import non_vacancy_reason
from jobradar.search import SearchConfig
from jobradar.sources import HimalayasFeed

# --- experience: required work is never "no experience"; unknown is never confirmed ---


@pytest.mark.parametrize(
    "title,description",
    [
        ("Junior Data Analyst", "Кандидаты без опыта не рассматриваются. SQL, Excel."),
        ("Data Analyst Intern", "Candidates without experience will not be considered."),
        ("Data Analyst Intern", "Previous internship experience in analytics is required."),
        ("Data Analyst Intern", "Internship requires 1 year of experience with SQL."),
        ("Стажер аналитик данных", "Требуется опыт работы от 2 лет."),
        ("Стажер аналитик данных", "Опыт от 18 месяцев."),
        ("Data Analyst Intern", "Contract for 6 months; must have 1 year commercial experience."),
        # A junior title alone is a level, not proof that work experience is optional.
        ("Junior Data Analyst", "SQL, Excel, Power BI."),
        ("Младший аналитик данных", "SQL, Excel."),
    ],
)
def test_required_or_unknown_experience_is_not_no_experience(title, description):
    assert not accepts_no_work_experience(title, None, description)


@pytest.mark.parametrize(
    "title,description",
    [
        ("Стажер аналитик данных", "Возраст от 18 лет. Студенты старших курсов. SQL."),
        ("Data Analyst Intern", "No prior experience required; 18+ only."),
        ("Data Analyst Intern", "Internship duration is 3 months minimum. SQL."),
        ("Data Analyst Intern", "Стажировка длится 3 месяца, с возможностью работы в офисе."),
        ("Data Analyst Intern", "Срок стажировки: 6 месяцев. SQL, Excel."),
        ("Data Analyst Intern", "3-month paid internship. SQL."),
        ("Junior Data Analyst", "Опыт работы не требуется. Учебные проекты приветствуются."),
    ],
)
def test_age_and_programme_length_are_not_experience(title, description):
    assert accepts_no_work_experience(title, None, description)


def test_silent_junior_analyst_is_shown_with_honest_label(settings, vacancy):
    v = vacancy.model_copy(
        update={
            "title": "Junior Data Analyst",
            "experience_requirement": None,
            "description": "SQL, Excel, Power BI and statistics. Mentorship.",
            "skills": ["SQL", "Excel"],
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert match.eligible
    assert "не указана" in match.reason
    assert "опыт работы не обязателен" not in match.reason


def test_confirmed_no_experience_is_stated_in_reason(settings, vacancy):
    v = vacancy.model_copy(
        update={
            "title": "Data Analyst Intern",
            "experience_requirement": None,
            "description": "SQL and Excel. No work experience required. Coursework projects ok.",
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert match.eligible and "опыт работы не обязателен" in match.reason


async def test_silent_junior_is_excluded_by_no_experience_filter(rig, vacancy):
    from jobradar.preferences import VacancyFilters

    junior = vacancy.model_copy(
        update={
            "title": "Junior Python Backend Developer",
            "experience_requirement": None,
            "external_id": "j1",
            "company": "A",
        }
    )
    intern = vacancy.model_copy(
        update={
            "title": "Python Backend Intern",
            "experience_requirement": None,
            "external_id": "i1",
            "company": "B",
        }
    )
    for row in (junior, intern):
        await rig.repo.upsert(row, rig.matcher.evaluate(row))
    await rig.repo.set_preferences(VacancyFilters(no_experience=True, minimum_score=55))
    rows, total = await rig.repo.listing(minimum=0)
    assert total == 1 and rows[0].external_id == "i1"


# --- geography: availability from Kazakhstan is never inferred from prose ---------


def _v(vacancy, **update):
    return vacancy.model_copy(update={"country": None, "description": "Python.", **update})


@pytest.mark.parametrize(
    "location,description",
    [
        ("Austin, Texas, United States", "Our customers worldwide love us."),
        ("Remote - USA", "Serving clients worldwide."),
        ("USA", "We operate worldwide."),
        ("Berlin, Germany", "Remote-friendly team, offices worldwide."),
        ("Remote (EMEA)", "Python."),
        (None, "Remote role. Our product is used worldwide."),
    ],
)
def test_worldwide_in_prose_does_not_prove_kazakhstan_access(vacancy, location, description):
    v = _v(vacancy, location=location, employment_format="Remote", description=description)
    assert location_score(v) is None


@pytest.mark.parametrize(
    "location,description",
    [
        ("Remote, worldwide (anywhere)", "Python."),
        ("Remote (Kazakhstan, Germany)", "Python."),
        (None, "Fully remote, we hire candidates worldwide."),
        (None, "Удалённая работа из любой страны."),
        ("Almaty; Berlin", "Python."),
    ],
)
def test_explicit_access_is_still_accepted(vacancy, location, description):
    v = _v(vacancy, location=location, employment_format="Remote", description=description)
    assert location_score(v) is not None


def test_telegram_worldwide_requires_hiring_context():
    base = SimpleNamespace(
        message_id=7, date=utcnow(), chat=SimpleNamespace(id=-1001234567890, username="jobs_kz")
    )
    advert = SimpleNamespace(
        **vars(base), text="Junior Python Developer\nRemote team, clients worldwide."
    )
    hiring = SimpleNamespace(
        **vars(base), text="Junior Python Developer\nRemote, hiring worldwide. Python."
    )
    assert normalize_channel_post(advert) is None
    assert normalize_channel_post(hiring).location == "Worldwide remote"


# --- non-vacancies: events, course enrolment, candidate resumes -------------------


@pytest.mark.parametrize(
    "text,reason",
    [
        (
            "Astana Hub приглашает на Demo Day стартапов!\nРегистрация по ссылке. "
            "Спикеры: ведущий разработчик. Астана",
            "мероприятие",
        ),
        (
            "Карьерный форум для IT-специалистов 20 декабря, Астана. Разработчик? Приходи!",
            "мероприятие",
        ),
        ("Workshop: как стать Data Analyst. Регистрация открыта. Алматы", "мероприятие"),
        (
            "Открыт набор на программу TechOrda: бесплатное обучение Python разработчик. Астана",
            "обучение",
        ),
        ("Junior Python developer ищет работу. Опыт 1 год, Django. Алматы", "Резюме"),
    ],
)
def test_events_courses_and_resumes_are_not_vacancies(text, reason):
    found = non_vacancy_reason(text.split("\n")[0], text, "telegram")
    assert found is not None and reason in found


@pytest.mark.parametrize(
    "text",
    [
        "Стажёр Data Analyst в Kaspi\nОбязанности: SQL-отчёты. Зарплата 200 000 ₸. Астана",
        "Ищем Junior Python разработчика в команду. Обучение за счёт компании. Алматы",
        "Набор на стажировку Python developer! Присылайте резюме. Астана",
        "Data Science Intern\nSpeaker at internal meetups is a plus. We're hiring! Almaty",
        "Junior Data Analyst\nУчастие в проектах. Отправляйте резюме на почту. Алматы",
    ],
)
def test_real_postings_survive_event_and_course_rules(text):
    assert non_vacancy_reason(text.split("\n")[0], text, "telegram") is None


# --- queue: a hidden or already-seen posting is never sent -------------------------


async def test_hidden_after_enqueue_is_cancelled_without_refresh(rig, vacancy):
    stored = await rig.repo.upsert(vacancy, rig.matcher.evaluate(vacancy))
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    assert await rig.notifications.enqueue("hidden-slot", utcnow()) == 1
    rig.provider.refresh = AsyncMock(return_value=vacancy)
    await rig.repo.hide(stored.id)
    assert await rig.notifications.dispatch() == 0
    rig.provider.refresh.assert_not_awaited()
    rig.sender.send.assert_not_awaited()
    async with rig.db.sessions() as session:
        row = await session.scalar(select(Notification))
        assert row.status == "cancelled" and row.last_error == "already_seen"


async def test_hidden_during_refresh_is_not_sent(rig, vacancy):
    stored = await rig.repo.upsert(vacancy, rig.matcher.evaluate(vacancy))
    await rig.repo.set_setting("last_successful_collection", utcnow().isoformat())
    await rig.notifications.enqueue("hidden-inflight", utcnow())

    async def refresh(_):
        await rig.repo.hide(stored.id)
        return vacancy

    rig.provider.refresh = refresh
    assert await rig.notifications.dispatch() == 0
    rig.sender.send.assert_not_awaited()
    async with rig.db.sessions() as session:
        row = await session.scalar(select(Notification))
        assert row.status == "cancelled" and row.attempts == 0


# --- database growth -------------------------------------------------------------


async def test_compact_trims_old_inactive_text_but_keeps_identity_and_saved(rig, vacancy):
    long = "Python FastAPI. " * 400
    old = vacancy.model_copy(update={"external_id": "old", "description": long})
    kept = vacancy.model_copy(update={"external_id": "saved", "description": long, "company": "S"})
    active = vacancy.model_copy(update={"external_id": "active", "description": long})
    ids = {}
    for row in (old, kept, active):
        ids[row.external_id] = (await rig.repo.upsert(row, rig.matcher.evaluate(row))).id
    await rig.repo.set_saved(ids["saved"], True)
    async with rig.db.sessions() as session, session.begin():
        await session.execute(
            update(Vacancy)
            .where(Vacancy.external_id.in_(["old", "saved"]))
            .values(is_active=False, updated_at=utcnow() - timedelta(days=40))
        )
        session.add(CollectionRun(started_at=utcnow() - timedelta(days=400), queries=[]))
        session.add(CollectionRun(started_at=utcnow(), queries=[]))
    await rig.repo.compact()
    async with rig.db.sessions() as session:
        rows = {v.external_id: v for v in await session.scalars(select(Vacancy))}
        runs = list(await session.scalars(select(CollectionRun)))
    assert len(rows["old"].description) == 2000 and rows["old"].fingerprint
    assert rows["saved"].description == long and rows["active"].description == long
    assert len(runs) == 1


# --- sources: isolation, budgets, conditional requests, Telegram session ----------


def test_himalayas_request_cap_and_interval():
    searches = [{"q": f"q{i}"} for i in range(10)]
    assert HimalayasFeed(kind="himalayas", searches=searches).interval_hours == 6
    with pytest.raises(ValidationError):
        HimalayasFeed(kind="himalayas", searches=searches, max_pages=2)
    with pytest.raises(ValidationError):
        HimalayasFeed(kind="himalayas", searches=[{"q": "python"}], interval_hours=3)


def test_generic_cooldown_does_not_name_headhunter():
    assert "HeadHunter" not in str(ProviderCooldown(utcnow()))


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_malformed_posting_is_skipped_and_blocks_board_closure(settings):
    good = {"id": 1, "title": "Junior Python Developer", "absolute_url": "https://x.io/1"}
    bad = {"id": 2, "title": "Data Analyst Intern", "absolute_url": "http://x.io/2"}
    board = ATSProvider(
        _client(lambda r: httpx.Response(200, json={"jobs": [good, bad]})),
        settings,
        "greenhouse",
        "acme",
        "Acme",
        sleep=AsyncMock(),
    )
    rows = [row async for row in board.collect()]
    assert [row.external_id for row in rows] == ["1"]
    assert board.truncated is True  # The registry never closes postings on this pass.


async def test_board_with_only_malformed_postings_fails(settings):
    bad = {"id": 2, "title": "Intern", "absolute_url": "http://x.io/2"}
    board = ATSProvider(
        _client(lambda r: httpx.Response(200, json={"jobs": [bad]})),
        settings,
        "greenhouse",
        "acme",
        "Acme",
        sleep=AsyncMock(),
    )
    with pytest.raises(ProviderError):
        _ = [row async for row in board.collect()]


async def test_conditional_get_reuses_validators_and_handles_304(settings):
    seen = []

    def handle(request):
        seen.append(dict(request.headers))
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=b"<rss/>", headers={"ETag": '"v1"'})

    http = SourceHttp(_client(handle), settings, "rss:x", "Feed", sleep=AsyncMock())
    first = await http.get("https://example.kz/feed", conditional=True)
    second = await http.get("https://example.kz/feed", conditional=True)
    assert first.status == 200 and second.status == 304
    assert "if-none-match" not in seen[0] and seen[1]["if-none-match"] == '"v1"'
    # Without conditional=True a stray 304 is still an error, never silent success.
    with pytest.raises(ProviderError):
        await SourceHttp(
            _client(lambda r: httpx.Response(304)), settings, "x", "X", sleep=AsyncMock()
        ).get("https://example.kz/other")


async def test_busy_telegram_session_never_opens_second_connection(settings):
    factory = AsyncMock()

    @asynccontextmanager
    async def busy():
        yield None

    provider = TelegramChannelProvider(
        settings, ["@python_jobs"], client_factory=factory, session_guard=busy
    )
    with pytest.raises(ProviderCooldown, match="busy"):
        _ = [row async for row in provider.collect()]
    factory.assert_not_called()


async def test_forced_run_keeps_strict_aggregator_interval(settings, tmp_path):
    class Repo:
        def __init__(self):
            self.saved = {}

        async def setting(self, key, default=None):
            return self.saved.get(key, default)

        async def set_setting(self, key, value):
            self.saved[key] = json.loads(json.dumps(value))

    class Feed:
        def __init__(self, strict):
            self.strict_interval, self.calls = strict, 0

        async def collect(self):
            self.calls += 1
            return
            yield

    path = tmp_path / "sources.json"
    path.write_text(json.dumps({"headhunter_enabled": False}), encoding="utf-8")
    repo = Repo()
    registry = ProviderRegistry(
        None, settings.model_copy(update={"sources_config": path}), SearchConfig(), repo
    )
    strict, normal = Feed(True), Feed(False)

    async def reload():
        registry.providers = {"himalayas": strict, "rss:x": normal}
        registry.intervals = {"himalayas": timedelta(hours=6), "rss:x": timedelta(hours=3)}

    registry.reload = reload
    later = (utcnow() + timedelta(hours=5)).isoformat()
    repo.saved["source_health"] = {
        "himalayas": {"next_attempt_at": later},
        "rss:x": {"next_attempt_at": later},
    }
    _ = [row async for row in registry.collect(force=True)]
    assert strict.calls == 0 and normal.calls == 1


async def test_brave_budget_untouched_by_review_changes(rig):
    """Filters and the new queue checks never reserve Brave requests."""
    from jobradar.preferences import VacancyFilters

    await rig.repo.set_setting("brave_request_budget", {"requests": []})
    await rig.repo.set_preferences(VacancyFilters(categories=["data_analyst"]))
    await rig.repo.listing()
    await rig.repo.compact()
    async with rig.db.engine.connect() as connection:
        value = await connection.scalar(
            text("SELECT value FROM application_settings WHERE key='brave_request_budget'")
        )
    parsed = json.loads(value) if isinstance(value, str) else value
    assert parsed == {"requests": []}


async def test_reclassify_migration_keeps_rows_and_budget(rig, migrated_database):
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {
        **os.environ,
        "DATABASE_URL": migrated_database,
        "ADMIN_API_KEY": "migration-test-key-0000000000000000",
    }

    def alembic(*args):
        subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=Path(__file__).parents[1],
            env=env,
            check=True,
            capture_output=True,
        )

    budget = {"requests": ["2026-12-11T00:00:00Z"]}
    await rig.repo.set_setting("brave_request_budget", budget)
    await rig.db.engine.dispose()
    alembic("downgrade", "d6f3a14b902c")
    try:
        async with rig.db.engine.begin() as connection:
            for external_id, title, location, description in [
                ("junior", "Junior Data Analyst", "Astana", "SQL and Excel."),
                ("event", "Data Analyst Intern", "Astana", "Хакатон! Регистрация по ссылке."),
                ("us", "Python Intern", "Austin, United States", "Customers worldwide."),
            ]:
                await connection.execute(
                    text(
                        "INSERT INTO vacancies (source,external_id,title,location,url,"
                        "collected_at,updated_at,relevance_score,matching_reason,is_active,"
                        "skills,description,employment_format,no_work_experience,category) "
                        "VALUES ('telegram',:e,:t,:l,'https://t.me/example/1',now(),now(),80,"
                        "'old',true,'[]',:d,'Remote',true,'data_analyst')"
                    ),
                    {"e": external_id, "t": title, "l": location, "d": description},
                )
        await rig.db.engine.dispose()
    finally:
        alembic("upgrade", "head")
    async with rig.db.engine.connect() as connection:
        rows = {
            r.external_id: r
            for r in await connection.execute(
                text("SELECT external_id,is_active,no_work_experience FROM vacancies")
            )
        }
    assert len(rows) == 3
    assert rows["junior"].is_active and not rows["junior"].no_work_experience
    assert not rows["event"].is_active and not rows["us"].is_active
    assert await rig.repo.setting("brave_request_budget") == budget
