import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Annotated, Literal

from aiogram import Bot
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse

from jobradar import web
from jobradar.config import Settings, get_settings
from jobradar.logging import configure_logging
from jobradar.models import Vacancy, utcnow
from jobradar.notifications import DeliveryError
from jobradar.preferences import VacancyFilters
from jobradar.providers.hh import ProviderError
from jobradar.quality import source_home, source_label
from jobradar.repository import Place, Repository, Sort
from jobradar.resources import Resources
from jobradar.scheduling import next_window
from jobradar.schemas import (
    CardPage,
    ChannelChange,
    HiddenState,
    PausedState,
    SavedState,
    SourceLink,
    VacancyCard,
    VacancyOut,
    VacancyPage,
)
from jobradar.telegram import TelegramSender

log = logging.getLogger(__name__)
VacancyId = Annotated[int, Path(ge=1, le=2**63 - 1)]


async def build_cards(repo: Repository, rows: list[Vacancy]) -> list[VacancyCard]:
    notes = await repo.annotations(rows)
    return [
        VacancyCard(
            **VacancyOut.model_validate(v).model_dump(),
            source_label=source_label(v.source, v.company),
            source_home=source_home(v.source),
            saved=notes[v.id]["saved"],
            hidden=notes[v.id]["hidden"],
            seen=notes[v.id]["seen"],
            also=[
                SourceLink(label=source_label(o.source, o.company), url=o.url)
                for o in notes[v.id]["also"]
            ],
        )
        for v in rows
    ]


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
        request: Request,
        r: Annotated[Resources, Depends(res)],
        key: Annotated[str | None, Header(alias="X-Admin-API-Key")] = None,
    ) -> None:
        secret = r.settings.admin_api_key.get_secret_value()
        if key is not None:
            if secrets.compare_digest(key.encode(), secret.encode()):
                return
        elif web.web_request(request, secret):
            return
        raise HTTPException(401, "Invalid API key")

    protected = [Depends(authorize)]
    web.install(
        app,
        lambda request: request.app.state.resources.settings.admin_api_key.get_secret_value(),
        lambda request: request.app.state.resources.repo,
    )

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
        status = await r.provider.status()
        companies = {f"{c['kind']}:{c['board']}": c["company"] for c in status["companies"]}
        status["labels"] = {
            source: source_label(source, companies.get(source)) for source in status["health"]
        }
        return status

    @app.get("/api/v1/preferences", response_model=VacancyFilters, dependencies=protected)
    async def preferences(r: Annotated[Resources, Depends(res)]) -> VacancyFilters:
        return await r.repo.preferences()

    @app.put("/api/v1/preferences", response_model=VacancyFilters, dependencies=protected)
    async def set_preferences(
        body: VacancyFilters, r: Annotated[Resources, Depends(res)]
    ) -> VacancyFilters:
        return await r.repo.set_preferences(body)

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

    @app.get("/api/v1/cards", response_model=CardPage, dependencies=protected)
    async def cards(
        r: Annotated[Resources, Depends(res)],
        view: Literal["feed", "saved", "hidden"] = "feed",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
        minimum_score: Annotated[int | None, Query(ge=0, le=100)] = None,
        keyword: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        sort: Sort = "best",
        place: Place | None = None,
        unseen: bool = False,
    ) -> dict:
        if view == "feed":
            rows, total = await r.repo.listing(
                limit, offset, minimum_score, keyword, sort, place=place, unseen=unseen
            )
        else:
            rows, total = await r.repo.marked(view, limit, offset)
        items = await build_cards(r.repo, rows)
        return {"total": total, "items": items, "limit": limit, "offset": offset}

    @app.get("/api/v1/cards/random", response_model=VacancyCard, dependencies=protected)
    async def random_card(r: Annotated[Resources, Depends(res)]) -> VacancyCard:
        vacancy = await r.repo.random()
        if vacancy is None:
            raise HTTPException(404, "No suitable vacancies")
        await r.repo.view(vacancy.id, "web")
        return (await build_cards(r.repo, [vacancy]))[0]

    @app.put("/api/v1/vacancies/{vacancy_id}/saved", dependencies=protected)
    async def set_saved(
        vacancy_id: VacancyId, body: SavedState, r: Annotated[Resources, Depends(res)]
    ) -> SavedState:
        try:
            return SavedState(saved=await r.repo.set_saved(vacancy_id, body.saved))
        except LookupError:
            raise HTTPException(404, "Vacancy not found") from None

    @app.put("/api/v1/vacancies/{vacancy_id}/hidden", dependencies=protected)
    async def set_hidden(
        vacancy_id: VacancyId, body: HiddenState, r: Annotated[Resources, Depends(res)]
    ) -> HiddenState:
        try:
            return HiddenState(hidden=await r.repo.set_hidden(vacancy_id, body.hidden))
        except LookupError:
            raise HTTPException(404, "Vacancy not found") from None

    @app.post("/api/v1/vacancies/{vacancy_id}/opened", status_code=204, dependencies=protected)
    async def opened(vacancy_id: VacancyId, r: Annotated[Resources, Depends(res)]) -> None:
        # Opening a posting counts as seen: it is then not sent again automatically.
        try:
            await r.repo.mark(vacancy_id, "web")
        except LookupError:
            raise HTTPException(404, "Vacancy not found") from None

    @app.get("/api/v1/overview", dependencies=protected)
    async def overview(r: Annotated[Resources, Depends(res)]) -> dict:
        stats = await r.repo.stats()
        heartbeat = stats["worker_heartbeat"]
        alive = bool(heartbeat) and utcnow() - datetime.fromisoformat(heartbeat) < timedelta(
            seconds=r.settings.worker_health_max_age_seconds
        )
        return {
            "stats": stats,
            "worker_alive": alive,
            "timezone": r.settings.timezone,
            "notifications": {
                "enabled": r.settings.notifications_enabled,
                "paused": stats["notifications_paused"],
                "times": r.settings.notification_times.split(","),
                "next_window": next_window(r.settings),
                "max_per_run": r.settings.max_notifications_per_run,
            },
            "thresholds": {
                "notify": r.settings.min_relevance_score,
                "store": r.settings.storage_min_score,
                "max_age_days": r.settings.vacancy_max_age_days,
            },
            "collection_interval_minutes": r.settings.collection_interval_minutes,
        }

    @app.put("/api/v1/notifications/paused", dependencies=protected)
    async def set_paused(body: PausedState, r: Annotated[Resources, Depends(res)]) -> dict:
        await r.repo.set_setting("notifications_paused", body.paused)
        return {"paused": await r.repo.paused(), "enabled": r.settings.notifications_enabled}

    @app.post("/api/v1/sources/telegram-channels", dependencies=protected)
    async def change_channel(body: ChannelChange, r: Annotated[Resources, Depends(res)]) -> dict:
        try:
            channels = await r.provider.change_channel(body.channel, remove=body.remove)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"channels": channels}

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
