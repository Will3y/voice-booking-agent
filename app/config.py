"""Runtime settings, read from environment variables and an optional `.env` file.

Python note (coming from JS/TS): this replaces `process.env.X ?? default` scattered
around the code. `Settings` is a typed class; pydantic-settings fills each field from
the environment variable of the same name (case-insensitive), converts it to the
declared type and fails at startup with a readable error if a value is invalid.
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- App ---
    app_env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "sqlite:///./data/calls.db"
    retention_days: int = Field(default=30, ge=1)
    rules_file: Path = Path("config/rules.yaml")
    # Public https address of this backend, as ElevenLabs must call it.
    backend_url: str = ""

    # --- ElevenLabs ---
    # SecretStr hides the value in logs and reprs (`SecretStr('**********')`);
    # the real value is only available through `.get_secret_value()`.
    tool_shared_secret: SecretStr = SecretStr("")
    elevenlabs_api_key: SecretStr = SecretStr("")
    elevenlabs_agent_id: str = ""
    elevenlabs_webhook_secret: SecretStr = SecretStr("")

    # --- Google Calendar ---
    calendar_backend: Literal["memory", "google"] = "memory"
    google_booking_calendar_id: str = ""
    # NoDecode: by default pydantic-settings expects JSON for list fields
    # (`["a","b"]`). We want a plain comma-separated value in `.env`, so we
    # turn decoding off and split the string ourselves in the validator below.
    google_busy_calendar_ids: Annotated[list[str], NoDecode] = []
    # Path to the service-account key file. Declared here because values in
    # `.env` are read into this class only: they are not exported to the
    # process environment, where google-auth would otherwise look for it.
    google_application_credentials: str = ""

    @field_validator("google_busy_calendar_ids", mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value


@lru_cache
def get_settings() -> Settings:
    """Return the settings, built once and then cached.

    `lru_cache` on a function without arguments is the usual Python way to get a
    lazy singleton. FastAPI routes receive it through `Depends(get_settings)`,
    which lets tests swap it for another `Settings` without touching the environment.
    """
    return Settings()
