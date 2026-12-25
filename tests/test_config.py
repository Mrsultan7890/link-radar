import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_reject_non_numeric_telegram_review_targets(tmp_path):
    with pytest.raises(ValidationError, match="numeric chat ID"):
        Settings(
            _env_file=None,
            database_path=str(tmp_path / "database.db"),
            telegram_review_chat_id="review-group",
        )

    with pytest.raises(ValidationError, match="numeric Telegram user IDs"):
        Settings(
            _env_file=None,
            database_path=str(tmp_path / "database.db"),
            telegram_admin_ids="not-a-user-id",
        )


def test_production_requires_https_and_complete_telegram_review(tmp_path):
    with pytest.raises(ValidationError, match="Production requires"):
        Settings(
            _env_file=None,
            env="production",
            database_path=str(tmp_path / "database.db"),
            session_secret="x" * 48,
            public_base_url="https://example.com",
        )
