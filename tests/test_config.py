import pytest
from pydantic import ValidationError


@pytest.mark.parametrize(
    "changes",
    [
        {"admin_api_key": "replace_with_at_least_32_random_characters"},
        {"database_url": "postgresql+asyncpg://jobradar:replace_with_password@db/jobradar"},
        {"bot_token": "your_telegram_bot_token"},
    ],
)
def test_rejects_placeholders_without_exposing_input(settings, changes):
    with pytest.raises(ValidationError) as exc:
        type(settings)(_env_file=None, **{**settings.model_dump(), **changes})
    for value in changes.values():
        assert value not in str(exc.value)


def test_api_can_start_before_telegram_is_configured(settings):
    assert settings.bot_token is None
    with pytest.raises(ValueError, match="Worker requires"):
        settings.require_telegram()
