from pydantic import Field, HttpUrl, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    bot_token: str = Field(min_length=20)
    database_url: str = "sqlite+aiosqlite:////app/data/database.db"
    log_level: str = "INFO"
    timezone: str = "Europe/Moscow"
    legal_mock_mode: bool = False
    privacy_policy_url: HttpUrl | None = None
    terms_of_service_url: HttpUrl | None = None
    consent_version: str = "1"

    @field_validator("privacy_policy_url", "terms_of_service_url", mode="before")
    @classmethod
    def empty_url_is_missing(cls, value):
        return None if value == "" else value

    @model_validator(mode="after")
    def require_legal_pages(self):
        if not self.legal_mock_mode and (
            self.privacy_policy_url is None or self.terms_of_service_url is None
        ):
            raise ValueError(
                "Укажите PRIVACY_POLICY_URL и TERMS_OF_SERVICE_URL "
                "или включите LEGAL_MOCK_MODE для локального тестирования"
            )
        return self

    @field_validator("database_url")
    @classmethod
    def sqlite_url(cls, value: str) -> str:
        if not value.startswith("sqlite+aiosqlite:///"):
            raise ValueError("DATABASE_URL должен быть URL sqlite+aiosqlite")
        return value
