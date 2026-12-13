import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from jobradar import web
from jobradar.api import create_app
from jobradar.config import Settings
from jobradar.matching import Match
from jobradar.models import utcnow
from jobradar.schemas import NormalizedVacancy
from jobradar.telegram import Commands

SECRET = "test-api-key-0000000000000000000000"
WEB = {"X-JobRadar-Web": "1"}


async def test_login_token_consumption_is_atomic_and_survives_new_client(rig):
    now = int(time.time())
    attempts = await asyncio.gather(
        *(rig.repo.consume_web_login("one-shared-link", now + 600, now) for _ in range(8))
    )
    assert attempts.count(True) == 1
    assert not await rig.repo.consume_web_login("one-shared-link", now + 600, now)
    assert await rig.repo.consume_web_login("different-link", now + 600, now)


# ---------- Signed session and login tokens ----------


def test_session_token_roundtrip_and_tampering():
    now = 1_800_000_000.0
    token = web.issue_session(SECRET, now)
    assert web.valid_session(token, SECRET, now)
    assert not web.valid_session(token, SECRET + "x", now)
    expires, signature = token.split(".")
    assert not web.valid_session(f"{int(expires) + 1}.{signature}", SECRET, now)
    assert not web.valid_session(f"{expires}.{'0' * 64}", SECRET, now)
    assert not web.valid_session(token, SECRET, now + web.SESSION_TTL_SECONDS + 1)
    for junk in (None, "", "abc", "1.2.3", "x" * 200, f"-1.{signature}"):
        assert not web.valid_session(junk, SECRET, now)


def test_session_rejects_expiry_beyond_lifetime():
    now = 1_800_000_000.0
    far = int(now + web.SESSION_TTL_SECONDS * 10)
    forged = f"{far}.{web._signature(SECRET, far)}"
    assert not web.valid_session(forged, SECRET, now)


def test_login_token_is_short_lived_and_signed():
    now = 1_800_000_000.0
    token = web.issue_login_token(SECRET, now)
    nonce, expires = web.login_token_nonce(token, SECRET, now)
    assert expires == int(now + web.LOGIN_TTL_SECONDS) and nonce
    assert web.login_token_nonce(token, SECRET, now + web.LOGIN_TTL_SECONDS + 1) is None
    assert web.login_token_nonce(token, "other-secret-000000000000000000000", now) is None
    parts = token.split(".")
    assert web.login_token_nonce(f"{parts[0]}.other.{parts[2]}", SECRET, now) is None
    assert web.login_token_nonce("1.2", SECRET, now) is None
    assert web.issue_login_token(SECRET, now) != token  # fresh nonce each time


def test_web_url_must_be_plain_http_address():
    base = {
        "_env_file": None,
        "database_url": "postgresql+asyncpg://u@h/db",
        "admin_api_key": SECRET,
    }
    assert Settings(**base).web_url == "http://127.0.0.1:8089"
    assert Settings(**base, web_url="https://jobs.example.org/radar").web_url
    for bad in ("javascript:alert(1)", "http://x/#frag", "ftp://host", "http://a b"):
        with pytest.raises(ValidationError):
            Settings(**base, web_url=bad)


async def test_bot_sends_one_time_login_link(settings):
    sender = SimpleNamespace(send_text=AsyncMock())
    await Commands(SimpleNamespace(settings=settings), sender).execute("web")
    text = sender.send_text.await_args.args[0]
    match = re.search(r"<code>(http://127\.0\.0\.1:8089/#login=([^<]+))</code>", text)
    assert match, text
    assert web.login_token_nonce(match.group(2), settings.admin_api_key.get_secret_value())
    assert "10 минут" in text


# ---------- HTTP: pages, sign-in and cookie-authenticated API ----------


@pytest.fixture
async def browser(rig, monkeypatch):
    """A client that behaves like the web page: no API key header, cookies kept."""
    monkeypatch.setattr(web, "FAILED_LOGIN_DELAY_SECONDS", 0)
    app = create_app(rig.settings, rig)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def sign_in(client) -> None:
    response = await client.post("/web/login", json={"key": SECRET}, headers=WEB)
    assert response.status_code == 204, response.text


async def test_ui_shell_and_assets_have_strict_headers(browser):
    page = await browser.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["x-frame-options"] == "DENY"
    assert '<script src="/static/app.js" defer></script>' in page.text
    assert "<script>" not in page.text and " style=" not in page.text
    js = await browser.get("/static/app.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert "innerHTML" not in js.text and "eval(" not in js.text
    assert (await browser.get("/static/app.css")).status_code == 200
    assert (await browser.get("/static/web.py")).status_code == 404
    assert (await browser.get("/static/..%2Fweb.py")).status_code == 404
    # Swagger UI keeps working: the strict UI policy applies to the UI only.
    assert "content-security-policy" not in (await browser.get("/docs")).headers


async def test_sign_in_sets_strict_cookie_and_unlocks_api(browser):
    assert (await browser.get("/api/v1/cards", headers=WEB)).status_code == 401
    assert (await browser.get("/web/session")).json() == {"authenticated": False}
    response = await browser.post("/web/login", json={"key": SECRET}, headers=WEB)
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert SECRET.lower() not in cookie
    assert (await browser.get("/web/session")).json() == {"authenticated": True}
    cards = await browser.get("/api/v1/cards", headers=WEB)
    assert cards.status_code == 200
    assert cards.headers["cache-control"] == "no-store"
    # The cookie alone is not enough: a cross-site form cannot add the custom header.
    assert (await browser.get("/api/v1/cards")).status_code == 401
    assert (await browser.post("/api/v1/collect")).status_code == 401
    # A wrong explicit API key is never rescued by the cookie.
    bad = {**WEB, "X-Admin-API-Key": "wrong"}
    assert (await browser.get("/api/v1/cards", headers=bad)).status_code == 401
    await browser.post("/web/logout", headers=WEB)
    assert (await browser.get("/api/v1/cards", headers=WEB)).status_code == 401


async def test_sign_in_rejections(browser):
    assert (await browser.post("/web/login", json={"key": SECRET})).status_code == 403
    assert (await browser.post("/web/login", json={"key": "nope"}, headers=WEB)).status_code == 401
    assert (await browser.post("/web/login", json={}, headers=WEB)).status_code == 401
    assert (
        "set-cookie"
        not in (await browser.post("/web/login", json={"key": "nope"}, headers=WEB)).headers
    )


async def test_forged_or_expired_cookie_is_rejected(browser):
    browser.cookies.set(web.SESSION_COOKIE, f"{int(time.time()) + 3600}.{'a' * 64}")
    assert (await browser.get("/api/v1/cards", headers=WEB)).status_code == 401
    expired = web.issue_session(SECRET, time.time() - web.SESSION_TTL_SECONDS - 10)
    browser.cookies.set(web.SESSION_COOKIE, expired)
    assert (await browser.get("/api/v1/cards", headers=WEB)).status_code == 401


async def test_login_link_works_once(browser):
    token = web.issue_login_token(SECRET)
    first = await browser.post("/web/login", json={"token": token}, headers=WEB)
    assert first.status_code == 204 and "set-cookie" in first.headers
    browser.cookies.clear()
    again = await browser.post("/web/login", json={"token": token}, headers=WEB)
    assert again.status_code == 401
    stale = web.issue_login_token(SECRET, time.time() - web.LOGIN_TTL_SECONDS - 5)
    assert (await browser.post("/web/login", json={"token": stale}, headers=WEB)).status_code == 401


# ---------- Cards and actions ----------


async def test_cards_carry_attribution_marks_and_copies(browser, rig, vacancy):
    await sign_in(browser)
    await rig.collector.run()
    copy = NormalizedVacancy.model_validate(
        {
            **vacancy.model_dump(),
            "source": "himalayas",
            "external_id": "c/1",
            "url": "https://himalayas.app/j/1",
        }
    )
    await rig.repo.upsert(copy, Match(80, "copy", True))
    page = (await browser.get("/api/v1/cards", headers=WEB)).json()
    assert page["total"] == 1  # one card per posting
    card = page["items"][0]
    assert card["source"] == "hh" and card["source_label"] == "HeadHunter"
    assert card["source_home"] is None
    assert (card["saved"], card["hidden"], card["seen"]) == (False, False, False)
    assert card["also"] == [{"label": "Himalayas", "url": "https://himalayas.app/j/1"}]
    assert card["published_at"] and card["collected_at"]


async def test_save_hide_open_flow(browser, rig):
    await sign_in(browser)
    await rig.collector.run()
    vacancy_id = (await browser.get("/api/v1/cards", headers=WEB)).json()["items"][0]["id"]
    url = f"/api/v1/vacancies/{vacancy_id}"

    for _ in range(2):  # idempotent: a double click never flips state back
        saved = await browser.put(f"{url}/saved", json={"saved": True}, headers=WEB)
        assert saved.json() == {"saved": True}
    saved_view = (await browser.get("/api/v1/cards?view=saved", headers=WEB)).json()
    assert saved_view["total"] == 1 and saved_view["items"][0]["saved"] is True
    await browser.put(f"{url}/saved", json={"saved": False}, headers=WEB)
    assert (await browser.get("/api/v1/cards?view=saved", headers=WEB)).json()["total"] == 0

    assert (
        await browser.put(f"{url}/hidden", json={"hidden": True}, headers=WEB)
    ).status_code == 200
    assert (await browser.get("/api/v1/cards", headers=WEB)).json()["total"] == 0
    hidden = (await browser.get("/api/v1/cards?view=hidden", headers=WEB)).json()
    assert hidden["total"] == 1 and hidden["items"][0]["hidden"] is True
    await browser.put(f"{url}/hidden", json={"hidden": False}, headers=WEB)
    assert (await browser.get("/api/v1/cards", headers=WEB)).json()["total"] == 1

    assert (await browser.get("/api/v1/cards?unseen=true", headers=WEB)).json()["total"] == 1
    assert (await browser.post(f"{url}/opened", headers=WEB)).status_code == 204
    assert (await browser.get("/api/v1/cards?unseen=true", headers=WEB)).json()["total"] == 0
    card = (await browser.get("/api/v1/cards", headers=WEB)).json()["items"][0]
    assert card["seen"] is True

    missing = "/api/v1/vacancies/999999"
    assert (
        await browser.put(f"{missing}/saved", json={"saved": True}, headers=WEB)
    ).status_code == 404
    assert (
        await browser.put(f"{missing}/hidden", json={"hidden": False}, headers=WEB)
    ).status_code == 404
    assert (await browser.post(f"{missing}/opened", headers=WEB)).status_code == 404
    assert (await browser.post("/api/v1/vacancies/0/opened", headers=WEB)).status_code == 422


@pytest.mark.parametrize(
    "query,total",
    [
        ("place=astana", 1),
        ("place=kz", 1),
        ("place=almaty", 0),
        ("place=remote", 0),
        ("keyword=test%20comp", 1),  # company name
        ("keyword=sqlalchemy", 1),
        ("keyword=kotlin", 0),
        ("minimum_score=100", 1),  # the sample posting scores 100
    ],
)
async def test_feed_filters(browser, rig, query, total):
    await sign_in(browser)
    await rig.collector.run()
    response = await browser.get(f"/api/v1/cards?{query}", headers=WEB)
    assert response.status_code == 200, response.text
    assert response.json()["total"] == total


@pytest.mark.parametrize(
    "query", ["view=all", "place=moscow", "limit=51", "limit=0", "sort=random", "offset=-1"]
)
async def test_card_query_validation(browser, query):
    await sign_in(browser)
    assert (await browser.get(f"/api/v1/cards?{query}", headers=WEB)).status_code == 422


async def test_random_card_marks_view(browser, rig):
    await sign_in(browser)
    assert (await browser.get("/api/v1/cards/random", headers=WEB)).status_code == 404
    await rig.collector.run()
    card = (await browser.get("/api/v1/cards/random", headers=WEB)).json()
    assert card["source_label"] == "HeadHunter"
    assert (await browser.get("/api/v1/cards/random", headers=WEB)).status_code == 404
    assert (await browser.get("/api/v1/cards?unseen=true", headers=WEB)).json()["total"] == 0


# ---------- Overview, pause, sources, channels ----------


async def test_overview_and_pause(browser, rig):
    await sign_in(browser)
    overview = (await browser.get("/api/v1/overview", headers=WEB)).json()
    assert overview["worker_alive"] is False
    assert overview["notifications"]["paused"] is False
    assert overview["notifications"]["times"] == ["12:00", "18:00", "21:00"]
    assert overview["thresholds"] == {"notify": 70, "store": 55, "max_age_days": 7}
    assert overview["timezone"] == "Asia/Almaty"
    assert "admin_api_key" not in str(overview) and SECRET not in str(overview)
    await rig.repo.set_setting("worker_heartbeat", utcnow().isoformat())
    assert (await browser.get("/api/v1/overview", headers=WEB)).json()["worker_alive"] is True

    paused = await browser.put("/api/v1/notifications/paused", json={"paused": True}, headers=WEB)
    assert paused.json() == {"paused": True, "enabled": True}
    assert await rig.repo.paused() is True
    await browser.put("/api/v1/notifications/paused", json={"paused": False}, headers=WEB)
    assert await rig.repo.paused() is False
    bad = await browser.put("/api/v1/notifications/paused", json={"paused": "maybe"}, headers=WEB)
    assert bad.status_code == 422


async def test_sources_labels_and_channel_changes(browser, rig):
    await sign_in(browser)
    rig.provider.status = AsyncMock(
        return_value={
            "companies": [{"kind": "greenhouse", "board": "canonical", "company": "Canonical"}],
            "health": {"greenhouse:canonical": {"status": "ok"}, "rss:habr_career": {}},
        }
    )
    status = (await browser.get("/api/v1/sources", headers=WEB)).json()
    assert status["labels"] == {
        "greenhouse:canonical": "Greenhouse · Canonical",
        "rss:habr_career": "Хабр Карьера (RSS)",
    }

    async def change(value, *, remove=False):
        if value == "xx":
            raise ValueError("Use a Telegram channel username")
        return [] if remove else [value.lstrip("@")]

    rig.provider.change_channel = change
    added = await browser.post(
        "/api/v1/sources/telegram-channels", json={"channel": "@it_jobs_kz"}, headers=WEB
    )
    assert added.json() == {"channels": ["it_jobs_kz"]}
    removed = await browser.post(
        "/api/v1/sources/telegram-channels",
        json={"channel": "it_jobs_kz", "remove": True},
        headers=WEB,
    )
    assert removed.json() == {"channels": []}
    invalid = await browser.post(
        "/api/v1/sources/telegram-channels", json={"channel": "xx"}, headers=WEB
    )
    assert invalid.status_code == 422  # the registry rejects malformed names
    rejected = await browser.post(
        "/api/v1/sources/telegram-channels", json={"channel": "x" * 101}, headers=WEB
    )
    assert rejected.status_code == 422


async def test_api_key_clients_keep_working(rig):
    app = create_app(rig.settings, rig)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Admin-API-Key": SECRET},
        ) as client,
    ):
        assert (await client.get("/api/v1/cards")).status_code == 200
        assert (await client.get("/api/v1/overview")).status_code == 200
