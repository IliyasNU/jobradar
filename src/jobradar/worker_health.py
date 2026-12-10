import asyncio
from datetime import datetime, timedelta

from jobradar.config import get_settings
from jobradar.db import Database
from jobradar.models import ApplicationSetting, utcnow


async def check() -> None:
    settings = get_settings()
    db = Database(settings)
    try:
        async with db.sessions() as session:
            row = await session.get(ApplicationSetting, "worker_heartbeat")
            if not row or utcnow() - datetime.fromisoformat(row.value) > timedelta(
                seconds=settings.worker_health_max_age_seconds,
            ):
                raise SystemExit(1)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(check())
