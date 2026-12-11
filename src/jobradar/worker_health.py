import asyncio
import json
import os
from datetime import UTC, datetime, timedelta

import asyncpg
from dotenv import load_dotenv


async def check() -> None:
    # A health probe must not import the bot, ORM, or the application's settings graph.
    load_dotenv()
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    max_age = int(os.environ.get("WORKER_HEALTH_MAX_AGE_SECONDS", "300"))
    connection = await asyncpg.connect(dsn, timeout=5, command_timeout=5)
    try:
        raw = await connection.fetchval(
            "SELECT value FROM application_settings WHERE key = $1",
            "worker_heartbeat",
        )
        value = json.loads(raw) if raw else None
        if not value or datetime.now(UTC) - datetime.fromisoformat(value) > timedelta(
            seconds=max_age
        ):
            raise SystemExit(1)
    finally:
        await connection.close()


if __name__ == "__main__":
    try:
        asyncio.run(check())
    except Exception:
        raise SystemExit(1) from None
