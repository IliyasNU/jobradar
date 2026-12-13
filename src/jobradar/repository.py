import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    cast,
    delete,
    exists,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from jobradar.config import Settings
from jobradar.db import Database
from jobradar.experience import accepts_no_work_experience
from jobradar.matching import Match
from jobradar.models import (
    ApplicationSetting,
    CollectionRun,
    Notification,
    Vacancy,
    VacancyView,
    utcnow,
)
from jobradar.preferences import FILTERS_KEY, VacancyFilters, vacancy_category
from jobradar.quality import fingerprint, source_rank
from jobradar.schemas import NormalizedVacancy

Sort = Literal["latest", "best"]
Place = Literal["astana", "almaty", "kz", "remote"]
# PostgreSQL case-insensitive regexes over location, country and work format (no \b in PG).
PLACE_PATTERNS: dict[str, str] = {
    "astana": "astana|астан|нур.?султан|nur.?sultan",
    "almaty": "almaty|алмат",
    "kz": "kazakhstan|казахстан|astana|астан|нур.?султан|nur.?sultan|almaty|алмат|"
    "shymkent|шымкент|karaganda|караганд",
    "remote": "remote|удал[её]н|дистанц|worldwide|anywhere",
}


@dataclass(frozen=True)
class Stored:
    id: int
    inserted: bool
    # Another source already holds the same posting (shown once, via the best source).
    duplicate: bool


class Repository:
    def __init__(self, db: Database, settings: Settings):
        self.db, self.settings = db, settings
        # One worker owns Telegram. Manual commands and the outbox share its repository.
        self.telegram_delivery = asyncio.Lock()

    async def consume_web_login(self, nonce: str, expires: int, now: int) -> bool:
        key = "web_login_tokens_used"
        async with self.db.sessions() as session, session.begin():
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 71924006})
            row = await session.get(ApplicationSetting, key)
            used = {
                k: v
                for k, v in (row.value if row else {}).items()
                if isinstance(v, int) and v > now
            }
            if nonce in used or expires <= now:
                return False
            used[nonce] = expires
            statement = insert(ApplicationSetting).values(key=key, value=used, updated_at=utcnow())
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["key"], set_={"value": used, "updated_at": utcnow()}
                )
            )
        return True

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

    async def preferences(self) -> VacancyFilters:
        defaults = VacancyFilters(minimum_score=max(55, self.settings.min_relevance_score))
        return VacancyFilters.model_validate(await self.setting(FILTERS_KEY, defaults.model_dump()))

    async def set_preferences(self, filters: VacancyFilters) -> VacancyFilters:
        validated = VacancyFilters.model_validate(filters.model_dump())
        await self.set_setting(FILTERS_KEY, validated.model_dump())
        return validated

    def preference_conditions(self, preferences: VacancyFilters, model=Vacancy) -> tuple:
        conditions = [model.category.in_(preferences.categories)]
        if preferences.place:
            where = func.concat_ws(" ", model.location, model.country, model.employment_format)
            conditions.append(where.regexp_match(PLACE_PATTERNS[preferences.place], "i"))
        if preferences.no_experience:
            conditions.append(model.no_work_experience.is_(True))
        return tuple(conditions)

    async def matches_preferences(self, vacancy: Vacancy, *, automatic: bool = False) -> bool:
        preferences = await self.preferences()
        minimum = max(
            preferences.minimum_score,
            self.settings.min_relevance_score if automatic else self.settings.storage_min_score,
        )
        async with self.db.sessions() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            Vacancy.id == vacancy.id,
                            Vacancy.relevance_score >= minimum,
                            *self.preference_conditions(preferences),
                        )
                    )
                )
            )

    async def already_seen(self, vacancy_id: int) -> bool:
        """Owner hid, saved, opened or received any copy of this posting."""
        async with self.db.sessions() as session:
            return bool(
                await session.scalar(select(exists().where(Vacancy.id == vacancy_id, self.seen())))
            )

    async def compact(self, *, keep_days: int = 30, history_days: int = 180) -> None:
        """Bound database growth on a small VPS without losing dedup/notification history.

        Old inactive, unsaved postings keep their identity (fingerprint, URL, marks) but
        their long text is trimmed; old collection-run records are deleted.
        """
        cutoff = utcnow() - timedelta(days=keep_days)
        saved = exists(
            select(VacancyView.id).where(
                VacancyView.vacancy_id == Vacancy.id, VacancyView.view_type == "saved"
            )
        )
        async with self.db.sessions() as session, session.begin():
            await session.execute(
                update(Vacancy)
                .where(
                    Vacancy.is_active.is_(False),
                    Vacancy.updated_at < cutoff,
                    func.length(Vacancy.description) > 2000,
                    ~saved,
                )
                .values(description=func.left(Vacancy.description, 2000))
            )
            await session.execute(
                delete(CollectionRun).where(
                    CollectionRun.started_at < utcnow() - timedelta(days=history_days)
                )
            )

    async def upsert(self, vacancy: NormalizedVacancy, match: Match) -> Stored:
        values = vacancy.model_dump()
        values["url"] = str(vacancy.url)
        values.update(
            relevance_score=match.score,
            matching_reason=match.reason,
            updated_at=utcnow(),
            fingerprint=fingerprint(
                vacancy.source, vacancy.title, vacancy.company, vacancy.description
            ),
            source_rank=source_rank(vacancy.source),
            category=vacancy_category(vacancy.title),
            no_work_experience=accepts_no_work_experience(
                vacancy.title, vacancy.experience_requirement, vacancy.description
            ),
        )
        async with self.db.sessions() as session, session.begin():
            # collected_at is set on first discovery only and never moves afterwards.
            statement = insert(Vacancy).values(**values, collected_at=utcnow())
            row = (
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
                    ).returning(Vacancy.id, literal_column("(xmax = 0)").label("inserted"))
                )
            ).one()
            duplicate = False
            if values["fingerprint"]:
                other = aliased(Vacancy)
                duplicate = bool(
                    await session.scalar(
                        select(
                            exists().where(
                                other.fingerprint == values["fingerprint"],
                                other.id != row.id,
                                or_(
                                    other.source != vacancy.source,
                                    vacancy.source == "telegram",
                                ),
                            )
                        )
                    )
                )
            return Stored(row.id, bool(row.inserted), duplicate)

    async def deactivate_missing(self, source: str, seen: set[str]) -> int:
        """Close stored postings absent from a complete listing of the same source."""
        if not seen:
            return 0
        async with self.db.sessions() as session, session.begin():
            result = await session.execute(
                update(Vacancy)
                .where(
                    Vacancy.source == source,
                    Vacancy.is_active.is_(True),
                    Vacancy.external_id.not_in(sorted(seen)),
                )
                .values(is_active=False, updated_at=utcnow())
            )
            return result.rowcount or 0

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

    @staticmethod
    def same_posting(other) -> ColumnElement[bool]:
        """Another row of the same posting: another source, or another Telegram channel."""
        return and_(
            other.fingerprint == Vacancy.fingerprint,
            other.id != Vacancy.id,
            or_(other.source != Vacancy.source, Vacancy.source == "telegram"),
        )

    def group_ids(self):
        """IDs of this vacancy and its cross-source duplicates (correlated subquery)."""
        other = aliased(Vacancy)
        return (
            select(other.id)
            .where(or_(other.id == Vacancy.id, self.same_posting(other)))
            .correlate(Vacancy)
        )

    def _fresh(self, model, minimum: int | None) -> tuple:
        return (
            model.is_active.is_(True),
            func.coalesce(model.published_at, model.collected_at)
            >= utcnow() - timedelta(days=self.settings.vacancy_max_age_days),
            model.relevance_score
            >= (self.settings.min_relevance_score if minimum is None else minimum),
        )

    def eligible(
        self, minimum: int | None = None, *, preferences: VacancyFilters | None = None
    ) -> tuple:
        other = aliased(Vacancy)
        # Show one row per posting: the most authoritative eligible source, then the oldest.
        shadowed = exists(
            select(other.id)
            .where(
                self.same_posting(other),
                *self._fresh(other, minimum),
                *(self.preference_conditions(preferences, other) if preferences else ()),
                or_(
                    other.source_rank < Vacancy.source_rank,
                    and_(other.source_rank == Vacancy.source_rank, other.id < Vacancy.id),
                ),
            )
            .correlate(Vacancy)
        )
        return (
            *self._fresh(Vacancy, minimum),
            ~shadowed,
            ~self.group_viewed("hidden"),
            *(self.preference_conditions(preferences) if preferences else ()),
        )

    def group_viewed(self, view_type: str | None = None) -> ColumnElement[bool]:
        filters = [VacancyView.vacancy_id.in_(self.group_ids())]
        if view_type:
            filters.append(VacancyView.view_type == view_type)
        return exists(select(VacancyView.id).where(*filters).correlate(Vacancy))

    def group_notified(self, status: str | None = None) -> ColumnElement[bool]:
        filters = [Notification.vacancy_id.in_(self.group_ids())]
        if status:
            filters.append(Notification.status == status)
        else:
            filters.append(
                or_(
                    Notification.status != "cancelled",
                    Notification.last_error.is_(None),
                    Notification.last_error != "filters_changed",
                )
            )
        return exists(select(Notification.id).where(*filters).correlate(Vacancy))

    def seen(self) -> ColumnElement[bool]:
        """The owner already saw this posting: any view or a delivered notification."""
        return or_(self.group_viewed(), self.group_notified("sent"))

    async def listing(
        self,
        limit: int = 5,
        offset: int = 0,
        minimum: int | None = None,
        keyword: str | None = None,
        sort: Sort = "latest",
        *,
        place: Place | None = None,
        unseen: bool = False,
        seen_only: bool = False,
        below_threshold: bool = False,
    ) -> tuple[list[Vacancy], int]:
        preferences = await self.preferences()
        minimum = preferences.minimum_score if minimum is None else minimum
        if below_threshold:
            minimum = self.settings.storage_min_score
        filters = list(self.eligible(minimum, preferences=preferences))
        if below_threshold:
            filters.append(Vacancy.relevance_score < preferences.minimum_score)
        if place:
            where = func.concat_ws(
                " ", Vacancy.location, Vacancy.country, Vacancy.employment_format
            )
            filters.append(where.regexp_match(PLACE_PATTERNS[place], "i"))
        if unseen:
            filters.append(~self.seen())
        if seen_only:
            filters.append(self.seen())
        if keyword:
            literal = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{literal}%"
            filters.append(
                or_(
                    Vacancy.title.ilike(pattern, escape="\\"),
                    Vacancy.description.ilike(pattern, escape="\\"),
                    Vacancy.company.ilike(pattern, escape="\\"),
                    cast(Vacancy.skills, Text).ilike(pattern, escape="\\"),
                )
            )
        recent = func.coalesce(Vacancy.published_at, Vacancy.collected_at).desc()
        order = (Vacancy.relevance_score.desc(), recent, Vacancy.id.desc())
        if sort == "latest":
            order = (recent, Vacancy.id.desc())
        async with self.db.sessions() as session:
            total = await session.scalar(select(func.count(Vacancy.id)).where(*filters))
            if limit == 0:
                return [], total or 0
            rows = await session.scalars(
                select(Vacancy).where(*filters).order_by(*order).limit(limit).offset(offset)
            )
            return list(rows), total or 0

    async def random(self) -> Vacancy | None:
        preferences = await self.preferences()
        async with self.db.sessions() as session:
            return await session.scalar(
                select(Vacancy)
                .where(
                    *self.eligible(preferences.minimum_score, preferences=preferences), ~self.seen()
                )
                .order_by(func.random())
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

    async def toggle_saved(self, vacancy_id: int) -> bool:
        """Save or unsave a vacancy; returns whether it is saved now."""
        async with self.db.sessions() as session, session.begin():
            removed = await session.execute(
                delete(VacancyView).where(
                    VacancyView.vacancy_id == vacancy_id, VacancyView.view_type == "saved"
                )
            )
            if removed.rowcount:
                return False
            if await session.get(Vacancy, vacancy_id) is None:
                raise LookupError("Vacancy not found")
            session.add(VacancyView(vacancy_id=vacancy_id, view_type="saved", viewed_at=utcnow()))
            return True

    async def mark(self, vacancy_id: int, view_type: str) -> None:
        """Record a view of an existing vacancy; LookupError if it is gone."""
        async with self.db.sessions() as session:
            if await session.get(Vacancy, vacancy_id) is None:
                raise LookupError("Vacancy not found")
        await self.view(vacancy_id, view_type)

    async def hide(self, vacancy_id: int) -> None:
        await self.mark(vacancy_id, "hidden")

    async def unmark(self, vacancy_id: int, view_type: str) -> None:
        async with self.db.sessions() as session, session.begin():
            if await session.get(Vacancy, vacancy_id) is None:
                raise LookupError("Vacancy not found")
            await session.execute(
                delete(VacancyView).where(
                    VacancyView.vacancy_id == vacancy_id, VacancyView.view_type == view_type
                )
            )

    async def set_saved(self, vacancy_id: int, saved: bool) -> bool:
        """Idempotent save/unsave (the web UI must not flip state on a double click)."""
        if saved:
            await self.mark(vacancy_id, "saved")
        else:
            await self.unmark(vacancy_id, "saved")
        return saved

    async def set_hidden(self, vacancy_id: int, hidden: bool) -> bool:
        if hidden:
            await self.hide(vacancy_id)
        else:
            await self.unmark(vacancy_id, "hidden")
        return hidden

    async def marked(
        self, view_type: str, limit: int = 20, offset: int = 0
    ) -> tuple[list[Vacancy], int]:
        """Saved or hidden vacancies, most recently marked first (closed ones included)."""
        joined = (VacancyView.vacancy_id == Vacancy.id, VacancyView.view_type == view_type)
        async with self.db.sessions() as session:
            total = await session.scalar(
                select(func.count(VacancyView.id)).where(VacancyView.view_type == view_type)
            )
            rows = await session.scalars(
                select(Vacancy)
                .join(VacancyView, and_(*joined))
                .order_by(VacancyView.viewed_at.desc(), Vacancy.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(rows), total or 0

    async def annotations(self, rows: list[Vacancy]) -> dict[int, dict[str, Any]]:
        """Per-row saved/hidden/seen flags and other copies, in a fixed number of queries."""
        ids = [v.id for v in rows]
        result: dict[int, dict[str, Any]] = {
            i: {"saved": False, "hidden": False, "seen": False, "also": []} for i in ids
        }
        if not ids:
            return result
        async with self.db.sessions() as session:
            marks = await session.execute(
                select(VacancyView.vacancy_id, VacancyView.view_type).where(
                    VacancyView.vacancy_id.in_(ids),
                    VacancyView.view_type.in_(("saved", "hidden")),
                )
            )
            for vacancy_id, view_type in marks:
                result[vacancy_id][view_type] = True
            for vacancy_id in await session.scalars(
                select(Vacancy.id).where(Vacancy.id.in_(ids), self.seen())
            ):
                result[vacancy_id]["seen"] = True
            prints = {v.fingerprint for v in rows if v.fingerprint}
            copies = (
                list(
                    await session.scalars(
                        select(Vacancy)
                        .where(Vacancy.fingerprint.in_(prints), Vacancy.is_active.is_(True))
                        .order_by(Vacancy.source_rank, Vacancy.id)
                    )
                )
                if prints
                else []
            )
        for v in rows:
            result[v.id]["also"] = [
                other
                for other in copies
                if other.fingerprint == v.fingerprint
                and other.id != v.id
                and (other.source != v.source or v.source == "telegram")
            ][:3]
        return result

    async def saved(self, limit: int = 10) -> list[Vacancy]:
        async with self.db.sessions() as session:
            rows = await session.scalars(
                select(Vacancy)
                .join(VacancyView, VacancyView.vacancy_id == Vacancy.id)
                .where(VacancyView.view_type == "saved")
                .order_by(VacancyView.viewed_at.desc(), Vacancy.id.desc())
                .limit(limit)
            )
            return list(rows)

    async def is_saved(self, vacancy_id: int) -> bool:
        async with self.db.sessions() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            VacancyView.vacancy_id == vacancy_id,
                            VacancyView.view_type == "saved",
                        )
                    )
                )
            )

    async def also_found(self, vacancy: Vacancy, limit: int = 3) -> list[Vacancy]:
        """Other active copies of the same posting, for "also published at" links."""
        if not vacancy.fingerprint:
            return []
        async with self.db.sessions() as session:
            rows = await session.scalars(
                select(Vacancy)
                .where(
                    Vacancy.fingerprint == vacancy.fingerprint,
                    Vacancy.id != vacancy.id,
                    Vacancy.is_active.is_(True),
                    or_(Vacancy.source != vacancy.source, vacancy.source == "telegram"),
                )
                .order_by(Vacancy.source_rank, Vacancy.id)
                .limit(limit)
            )
            return list(rows)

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
