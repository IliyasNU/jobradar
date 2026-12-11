from datetime import timedelta

import pytest

from jobradar.models import utcnow
from jobradar.worker_health import check


@pytest.mark.integration
async def test_worker_health_accepts_fresh_and_rejects_stale_or_missing(rig, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", rig.settings.database_url.get_secret_value())
    monkeypatch.setenv("WORKER_HEALTH_MAX_AGE_SECONDS", "300")
    with pytest.raises(SystemExit):
        await check()
    await rig.repo.set_setting("worker_heartbeat", utcnow().isoformat())
    await check()
    await rig.repo.set_setting("worker_heartbeat", (utcnow() - timedelta(minutes=6)).isoformat())
    with pytest.raises(SystemExit):
        await check()
