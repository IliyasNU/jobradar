from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from jobradar.scheduling import next_window, notification_triggers


def test_timezone_and_next_slot(settings):
    now = datetime(2026, 11, 17, 6, 0, tzinfo=UTC)  # 11:00 in Almaty
    assert next_window(settings, now) == "2026-11-17T12:00:00+05:00"
    assert str(notification_triggers(settings)[0].timezone) == "Asia/Almaty"
    assert next_window(settings, datetime(2026, 11, 17, 17, 0, tzinfo=UTC)) == (
        "2026-11-18T12:00:00+05:00"
    )


@pytest.mark.parametrize("times", ["25:00", "12:61", "12:00,12:00", "", "12:00, 18:00"])
def test_schedule_validation(settings, times):
    with pytest.raises(ValidationError):
        type(settings)(_env_file=None, **{**settings.model_dump(), "notification_times": times})
