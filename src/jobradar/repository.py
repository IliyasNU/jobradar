from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from jobradar.config import Settings
from jobradar.db import Database
from jobradar.matching import Match
from jobradar.models import (
    ApplicationSetting,
    CollectionRun,
    Notification,
    Vacancy,
    VacancyView,
    utcnow,
)
from jobradar.schemas import NormalizedVacancy

Sort = Literal["latest", "best"]


class Repository:
    def __init__(self, db: Database, settings: Settings):
        self.db, self.settings = db, settings

    async def setting(self, key: str, default: Any = None) -> Any:
        async with self.db.sessions() as session:
            row = await session.get(ApplicationSetting, key)
            return row.value if row else default

    async def set_setting(self, key: str, value: Any) -> None:
        async with self.db.sessions() as session, session.begin():
            statement = insert(ApplicationSetting).values(key=key, value=value, updated_at=utcnow())
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["key"],
                    set_={"value": value, "updated_at": utcnow()},
                )
            )

    async def paused(self) -> bool:
        return not self.settings.notifications_enabled or bool(
            await self.setting("notifications_paused", False)
        )

    async def upsert(self, vacancy: NormalizedVacancy, match: Match) -> None:
        values = vacancy.model_dump()
        values["url"] = str(vacancy.url)
        values.update(
            relevance_score=match.score, matching_reason=match.reason, updated_at=utcnow()
        )
        async with self.db.sessions() as session, session.begin():
            statement = insert(Vacancy).values(**values, collected_at=utcnow())
            await session.execute(
                statement.on_conflict_do_update(
                    constraint="uq_vacancy_source_external",
                    set_={
                        **values,
                        "published_at": func.coalesce(
                            statement.excluded.published_at,
                            Vacancy.published_at,
                        ),
                    },
                )
            )

    async def deactivate(self, source: str, external_id: str) -> None:
        async with self.db.sessions() as session, session.begin():
            await session.execute(
                update(Vacancy)
                .where(
                    Vacancy.source == source,
                    Vacancy.external_id == external_id,
                )
                .values(is_active=False, updated_at=utcnow())
            )

    async def expire(self) -> None:
        async with self.db.sessions() as session, session.begin():
            await session.execute(
                update(Vacancy)
                .where(
                    func.coalesce(Vacancy.published_at, Vacancy.collected_at)
                    < utcnow() - timedelta(days=self.settings.vacancy_max_age_days),
                )
                .values(is_active=False)
            )

    def eligible(self, minimum: int | None = None) -> tuple:
        return (
            Vacancy.is_active.is_(True),
            func.coalesce(Vacancy.published_at, Vacancy.collected_at)
            >= utcnow() - timedelta(days=self.settings.vacancy_max_age_days),
            Vacancy.relevance_score
            >= (self.settings.min_relevance_score if minimum is None else minimum),
        )

    async def listing(
        self,
        limit: int = 5,
        offset: int = 0,
        minimum: int | None = None,
        keyword: str | None = None,
        sort: Sort = "latest",
    ) -> tuple[list[Vacancy], int]:
        filters = list(self.eligible(minimum))
        if keyword:
            literal = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            filters.append(
                or_(
                    Vacancy.title.ilike(f"%{literal}%", escape="\\"),
                    Vacancy.description.ilike(f"%{literal}%", escape="\\"),
                )
            )
        recent = func.coalesce(Vacancy.published_at, Vacancy.collected_at).desc()
        order = (Vacancy.relevance_score.desc(), recent, Vacancy.id.desc())
        if sort == "latest":
            order = (recent, Vacancy.id.desc())
        async with self.db.sessions() as session:
            total = await session.scalar(select(func.count(Vacancy.id)).where(*filters))
            rows = await session.scalars(
                select(Vacancy).where(*filters).order_by(*order).limit(limit).offset(offset)
            )
            return list(rows), total or 0

    async def random(self) -> Vacancy | None:
        viewed = exists(select(VacancyView.id).where(VacancyView.vacancy_id == Vacancy.id))
        sent = exists(
            select(Notification.id).where(
                Notification.vacancy_id == Vacancy.id,
                Notification.status == "sent",
            )
        )
        async with self.db.sessions() as session:
            return await session.scalar(
                select(Vacancy)
                .where(*self.eligible())
                .order_by(
                    or_(viewed, sent).asc(),
                    func.random(),
                )
                .limit(1)
            )

    async def view(self, vacancy_id: int, view_type: str) -> None:
        async with self.db.sessions() as session, session.begin():
            await session.execute(
                insert(VacancyView)
                .values(
                    vacancy_id=vacancy_id,
                    view_type=view_type,
                    viewed_at=utcnow(),
                )
                .on_conflict_do_update(
                    constraint="uq_view_vacancy_type",
                    set_={"viewed_at": utcnow()},
                )
            )

    async def stats(self) -> dict[str, Any]:
        async with self.db.sessions() as session:
            total = await session.scalar(select(func.count(Vacancy.id)))
            relevant = await session.scalar(select(func.count(Vacancy.id)).where(*self.eligible()))
            delivered = await session.scalar(
                select(func.count(Notification.id)).where(
                    Notification.status == "sent",
                )
            )
            manual = await session.scalar(
                select(func.count(VacancyView.id)).where(
                    VacancyView.view_type == "manual",
                )
            )
        return {
            "total_collected": total or 0,
            "relevant": relevant or 0,
            "notifications_delivered": delivered or 0,
            "manual_unique_deliveries": manual or 0,
            "last_successful_collection": await self.setting("last_successful_collection"),
            "last_successful_broadcast": await self.setting("last_successful_broadcast"),
            "last_collection_result": await self.setting("last_collection_result"),
            "notifications_paused": await self.paused(),
            "worker_heartbeat": await self.setting("worker_heartbeat"),
        }

    async def collection_recent(self) -> bool:
        value = await self.setting("last_successful_collection")
        if not value:
            return False
        age = utcnow() - datetime.fromisoformat(value)
        return age < timedelta(minutes=self.settings.collection_interval_minutes * 2)

    async def start_collection(self, queries: list[str]) -> int:
        async with self.db.sessions() as session, session.begin():
            # The caller owns COLLECTION_LOCK; other running records represent interrupted runs.
            await session.execute(
                update(CollectionRun)
                .where(CollectionRun.status == "running")
                .values(
                    status="interrupted",
                    finished_at=utcnow(),
                )
            )
            row = CollectionRun(queries=queries)
            session.add(row)
            await session.flush()
            return row.id

    async def finish_collection(self, run_id: int, result: dict) -> None:
        async with self.db.sessions() as session, session.begin():
            await session.execute(
                update(CollectionRun)
                .where(CollectionRun.id == run_id)
                .values(
                    status=result["status"],
                    finished_at=utcnow(),
                    collected=result["collected"],
                    stored=result["stored"],
                    error_type=result.get("error_type"),
                )
            )

    async def collection_history(self, limit: int = 10, offset: int = 0) -> list[dict]:
        async with self.db.sessions() as session:
            rows = await session.scalars(
                select(CollectionRun)
                .order_by(
                    CollectionRun.started_at.desc(),
                    CollectionRun.id.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
            return [
                {
                    "id": r.id,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "status": r.status,
                    "collected": r.collected,
                    "stored": r.stored,
                    "error_type": r.error_type,
                    "queries": r.queries,
                }
                for r in rows
            ]
