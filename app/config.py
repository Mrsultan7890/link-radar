import secrets
from pathlib import Path
import re

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "development"
    app_name: str = "Gather"
    database_path: str = "./data/gather.db"
    database_max_bytes: int = 500 * 1024 * 1024
    database_soft_limit_ratio: float = 0.9
    session_secret: str = ""
    telegram_bot_token: str = ""
    telegram_review_chat_id: str = ""
    telegram_admin_ids: str = ""
    public_base_url: str = "http://127.0.0.1:8080"
    public_contact_email: str = ""
    adsense_client_id: str = ""
    adsense_slot_directory: str = ""
    request_body_max_bytes: int = 16_384

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        if not 16 * 1024 * 1024 <= self.database_max_bytes <= 500 * 1024 * 1024:
            raise ValueError("DATABASE_MAX_BYTES must be between 16 MiB and 500 MiB")
        if not 0.5 <= self.database_soft_limit_ratio < 1:
            raise ValueError("DATABASE_SOFT_LIMIT_RATIO must be between 0.5 and 1")
        if not 1_024 <= self.request_body_max_bytes <= 64 * 1_024:
            raise ValueError("REQUEST_BODY_MAX_BYTES must be between 1 KiB and 64 KiB")
        if self.telegram_review_chat_id and not re.fullmatch(
            r"-?\d+",
            self.telegram_review_chat_id,
        ):
            raise ValueError("TELEGRAM_REVIEW_CHAT_ID must be a numeric chat ID.")
        if any(not value.isdecimal() for value in self.telegram_admin_id_set):
            raise ValueError("TELEGRAM_ADMIN_IDS must contain numeric Telegram user IDs.")
        if self.env.lower() == "production":
            if len(self.session_secret) < 32:
                raise ValueError("Production requires at least 32 characters for SESSION_SECRET")
            if not self.public_base_url.startswith("https://"):
                raise ValueError("PUBLIC_BASE_URL must use HTTPS in production")
            if not self.telegram_review_enabled:
                raise ValueError(
                    "Production requires TELEGRAM_BOT_TOKEN, "
                    "TELEGRAM_REVIEW_CHAT_ID, and TELEGRAM_ADMIN_IDS"
                )
        elif not self.session_secret:
            self.session_secret = secrets.token_urlsafe(48)
        if any((self.telegram_bot_token, self.telegram_review_chat_id, self.telegram_admin_ids)) and not self.telegram_review_enabled:
            raise ValueError(
                "Telegram review requires TELEGRAM_BOT_TOKEN, "
                "TELEGRAM_REVIEW_CHAT_ID, and TELEGRAM_ADMIN_IDS"
            )
        if self.adsense_client_id and not re.fullmatch(r"ca-pub-\d{8,24}", self.adsense_client_id):
            raise ValueError("ADSENSE_CLIENT_ID must be a Google publisher ID.")
        if bool(self.adsense_client_id) != bool(self.adsense_slot_directory):
            raise ValueError(
                "ADSENSE_CLIENT_ID and ADSENSE_SLOT_DIRECTORY must be configured together."
            )
        if self.adsense_slot_directory and not self.adsense_slot_directory.isdigit():
            raise ValueError("ADSENSE_SLOT_DIRECTORY must contain digits only.")
        Path(self.database_path).expanduser().resolve().parent.mkdir(
            parents=True,
            exist_ok=True,
        )
        return self

    @property
    def telegram_admin_id_set(self) -> set[str]:
        return {
            value.strip()
            for value in self.telegram_admin_ids.split(",")
            if value.strip()
        }

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_review_chat_id)

    @property
    def telegram_review_enabled(self) -> bool:
        return self.telegram_enabled and bool(self.telegram_admin_id_set)

    @property
    def ads_enabled(self) -> bool:
        return bool(self.adsense_client_id and self.adsense_slot_directory)


settings = Settings()
