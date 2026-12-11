import logging
import secrets
from contextlib import asynccontextmanager
from typing import Annotated

from aiogram import Bot
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from jobradar.config import Settings, get_settings
from jobradar.logging import configure_logging
from jobradar.notifications import DeliveryError
from jobradar.providers.hh import ProviderError
from jobradar.repository import Sort
from jobradar.resources import Resources
from jobradar.schemas import VacancyOut, VacancyPage
from jobradar.telegram import TelegramSender

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, resources: Resources | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configured = settings or get_settings()
        configure_logging(configured.log_level)
        app.state.resources = resources or Resources(configured)
        try:
            yield
        finally:
            if resources is None:
                await app.state.resources.close()

    app = FastAPI(title="JobRadar", version="0.1.0", lifespan=lifespan)

    def res(request: Request) -> Resources:
        return request.app.state.resources

    async def authorize(
        r: Annotated[Resources, Depends(res)],
        key: Annotated[str | None, Header(alias="X-Admin-API-Key")] = None,
    ) -> None:
        if key is None or not secrets.compare_digest(
            key.encode(),
            r.settings.admin_api_key.get_secret_value().encode(),
        ):
            raise HTTPException(401, "Invalid API key")

    protected = [Depends(authorize)]

    @app.exception_handler(ProviderError)
    async def provider_error(request: Request, exc: ProviderError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": "Vacancy provider unavailable"})

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.error("api_failed error_type=%s", type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "Internal service error"})

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(r: Annotated[Resources, Depends(res)]) -> dict:
        try:
            await r.db.check_schema()
        except Exception:
            raise HTTPException(503, "Database unavailable or migrations required") from None
        return {"status": "ready"}

    @app.get("/api/v1/vacancies", response_model=VacancyPage, dependencies=protected)
    async def vacancies(
        r: Annotated[Resources, Depends(res)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
        minimum_score: Annotated[int | None, Query(ge=0, le=100)] = None,
        keyword: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        sort: Sort = "latest",
    ) -> dict:
        rows, total = await r.repo.listing(limit, offset, minimum_score, keyword, sort)
        return {"total": total, "items": rows, "limit": limit, "offset": offset}

    @app.get("/api/v1/vacancies/random", response_model=VacancyOut, dependencies=protected)
    async def random(r: Annotated[Resources, Depends(res)]) -> VacancyOut:
        vacancy = await r.repo.random()
        if vacancy is None:
            raise HTTPException(404, "No suitable vacancies")
        await r.repo.view(vacancy.id, "api")
        return vacancy

    @app.get("/api/v1/stats", dependencies=protected)
    async def stats(r: Annotated[Resources, Depends(res)]) -> dict:
        return await r.repo.stats()

    @app.get("/api/v1/sources", dependencies=protected)
    async def sources(r: Annotated[Resources, Depends(res)]) -> dict:
        return await r.provider.status()

    @app.post("/api/v1/collect", dependencies=protected)
    async def collect(
        r: Annotated[Resources, Depends(res)],
        force: Annotated[bool, Query()] = False,
    ) -> dict:
        # force skips per-source intervals only; cooldowns and the Brave budget still apply.
        return await r.collector.run(force=force)

    @app.get("/api/v1/collections", dependencies=protected)
    async def collections(
        r: Annotated[Resources, Depends(res)],
        limit: Annotated[int, Query(ge=1, le=100)] = 10,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict]:
        return await r.repo.collection_history(limit, offset)

    @app.post("/api/v1/notifications/test", dependencies=protected)
    async def test_notification(r: Annotated[Resources, Depends(res)]) -> dict:
        try:
            r.settings.require_telegram()
        except ValueError:
            raise HTTPException(503, "Telegram is not configured") from None
        try:
            async with Bot(r.settings.bot_token.get_secret_value()) as bot:
                await TelegramSender(bot, r.settings.admin_telegram_id).send_text(
                    "✅ JobRadar: тестовое уведомление. Подключение работает."
                )
        except (DeliveryError, ValueError):
            raise HTTPException(
                502, "Telegram delivery failed; check configuration and /start"
            ) from None
        return {"status": "sent"}

    return app


app = create_app()
