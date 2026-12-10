from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from jobradar.api import create_app


@pytest.fixture
async def client(rig):
    app = create_app(rig.settings, rig)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Admin-API-Key": rig.settings.admin_api_key.get_secret_value()},
        ) as client,
    ):
        yield client


async def test_health_and_readiness(client):
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert (await client.get("/ready")).status_code == 200


async def test_readiness_rejects_missing_migrations(client, rig, monkeypatch):
    from jobradar.db import SchemaNotReady

    monkeypatch.setattr(rig.db, "check_schema", AsyncMock(side_effect=SchemaNotReady("upgrade")))
    assert (await client.get("/ready")).status_code == 503
    assert (await client.get("/health")).status_code == 200


async def test_listing_and_random(client, rig):
    await rig.collector.run()
    response = await client.get("/api/v1/vacancies?limit=1&sort=best&minimum_score=70")
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["source"] == "hh"
    assert (await client.get("/api/v1/vacancies/random")).status_code == 200
    assert (await client.get("/api/v1/vacancies?keyword=%25")).json()["total"] == 0


async def test_protected_endpoints(client):
    paths = [
        ("GET", "/api/v1/vacancies"),
        ("GET", "/api/v1/vacancies/random"),
        ("GET", "/api/v1/stats"),
        ("POST", "/api/v1/collect"),
        ("POST", "/api/v1/notifications/test"),
    ]
    for method, path in paths:
        assert (
            await client.request(method, path, headers={"X-Admin-API-Key": "wrong"})
        ).status_code == 401


@pytest.mark.parametrize(
    "query", ["limit=0", "limit=101", "offset=-1", "minimum_score=101", "sort=bad"]
)
async def test_input_validation(client, query):
    assert (await client.get(f"/api/v1/vacancies?{query}")).status_code == 422


async def test_collect_stats_and_unconfigured_test(client):
    assert (await client.post("/api/v1/collect")).json()["status"] == "ok"
    stats = (await client.get("/api/v1/stats")).json()
    assert stats["relevant"] == 1
    assert "admin_telegram_id" not in stats
    assert (await client.post("/api/v1/notifications/test")).status_code == 503


async def test_random_empty(client):
    assert (await client.get("/api/v1/vacancies/random")).status_code == 404


async def test_persisted_collection_history(client):
    await client.post("/api/v1/collect")
    response = await client.get("/api/v1/collections")
    assert response.status_code == 200
    assert response.json()[0]["status"] == "ok"
    assert response.json()[0]["stored"] == 1


async def test_health_without_database(settings):
    # Liveness never opens the DB. Startup performs no DDL.
    resources = SimpleNamespace(settings=settings)
    app = create_app(settings, resources)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/api/v1/stats")).status_code == 401


async def test_provider_error_is_sanitized(client, rig):
    from jobradar.providers.hh import ProviderError

    rig.collector.run = AsyncMock(side_effect=ProviderError("do not expose upstream details"))
    response = await client.post("/api/v1/collect")
    assert response.status_code == 502 and "upstream" not in response.text
