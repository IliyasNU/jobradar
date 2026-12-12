from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Vacancy(Base):
    __tablename__ = "vacancies"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_vacancy_source_external"),
        CheckConstraint("relevance_score BETWEEN 0 AND 100", name="ck_vacancy_score"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(40), index=True)
    external_id: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(1000))
    company: Mapped[str | None] = mapped_column(String(1000))
    location: Mapped[str | None] = mapped_column(String(1000))
    country: Mapped[str | None] = mapped_column(String(100))
    salary_from: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    salary_to: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    salary_currency: Mapped[str | None] = mapped_column(String(20))
    salary_gross: Mapped[bool | None] = mapped_column(Boolean)
    employment_format: Mapped[str | None] = mapped_column(String(500))
    experience_requirement: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    skills: Mapped[list[str]] = mapped_column(JSON, default=list)
    url: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    relevance_score: Mapped[int] = mapped_column(Integer, index=True)
    matching_reason: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    # Same posting seen through several sources (company board, aggregator, channel repost).
    fingerprint: Mapped[str | None] = mapped_column(String(40), index=True)
    # Lower is more authoritative: 0 employer/ATS, 1 aggregator feed, 2 channel, 3 web index.
    source_rank: Mapped[int] = mapped_column(SmallInteger, default=3, server_default="3")
    category: Mapped[str] = mapped_column(String(24), default="backend", server_default="backend")
    no_work_experience: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class NotificationSlot(Base):
    __tablename__ = "notification_slots"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    outcome: Mapped[str] = mapped_column(String(40))


class Notification(Base):
    __tablename__ = "notification_history"
    __table_args__ = (
        UniqueConstraint("vacancy_id", "notification_type", name="uq_notification_vacancy_type"),
        CheckConstraint(
            "status IN ('queued','sending','sent','failed','cancelled')",
            name="ck_notification_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_notification_attempts"),
        Index("ix_outbox_due", "status", "scheduled_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id", ondelete="CASCADE"))
    slot_id: Mapped[str] = mapped_column(ForeignKey("notification_slots.id"))
    notification_type: Mapped[str] = mapped_column(String(30), default="automatic")
    status: Mapped[str] = mapped_column(String(20), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApplicationSetting(Base):
    __tablename__ = "application_settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VacancyView(Base):
    __tablename__ = "vacancy_views"
    __table_args__ = (UniqueConstraint("vacancy_id", "view_type", name="uq_view_vacancy_type"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(
        ForeignKey("vacancies.id", ondelete="CASCADE"),
        index=True,
    )
    view_type: Mapped[str] = mapped_column(String(30))
    viewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CollectionRun(Base):
    __tablename__ = "collection_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="running")
    collected: Mapped[int] = mapped_column(Integer, default=0)
    stored: Mapped[int] = mapped_column(Integer, default=0)
    error_type: Mapped[str | None] = mapped_column(String(100))
    queries: Mapped[list[str]] = mapped_column(JSON, default=list)
