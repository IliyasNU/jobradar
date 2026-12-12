from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from jobradar.config import Settings

WORKER_LOCK = 71924001
COLLECTION_LOCK = 71924002
QUEUE_LOCK = 71924003
DELIVERY_LOCK = 71924004
# One Telethon connection per user session across API and worker processes.
TELEGRAM_SESSION_LOCK = 71924007


class SchemaNotReady(RuntimeError):
    pass


class Database:
    def __init__(self, settings: Settings):
        self.engine = create_async_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            connect_args={"command_timeout": 60},
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def close(self) -> None:
        await self.engine.dispose()

    async def check_schema(self) -> None:
        expected = set(ScriptDirectory("migrations").get_heads())

        def check(connection):
            current = set(MigrationContext.configure(connection).get_current_heads())
            if not expected or current != expected:
                raise SchemaNotReady("Run alembic upgrade head before starting JobRadar")

        async with self.engine.connect() as connection:
            await connection.run_sync(check)


@asynccontextmanager
async def transaction_lock(
    db: Database,
    key: int,
) -> AsyncIterator[AsyncSession | None]:
    async with db.sessions() as session, session.begin():
        acquired = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}
        )
        yield session if acquired else None
