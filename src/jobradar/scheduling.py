from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger

from jobradar.config import Settings
from jobradar.models import utcnow


def notification_triggers(settings: Settings) -> list[CronTrigger]:
    return [
        CronTrigger(hour=int(t[:2]), minute=int(t[3:]), timezone=ZoneInfo(settings.timezone))
        for t in settings.notification_times.split(",")
    ]


def next_window(settings: Settings, now: datetime | None = None) -> str:
    now = now or utcnow()
    values = [
        trigger.get_next_fire_time(None, now + timedelta(seconds=1))
        for trigger in notification_triggers(settings)
    ]
    return min(v for v in values if v is not None).isoformat()


def current_slot(settings: Settings, hour: int, minute: int) -> tuple[str, datetime]:
    local = utcnow().astimezone(ZoneInfo(settings.timezone))
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return f"{settings.timezone}:{slot.isoformat(timespec='minutes')}", slot
