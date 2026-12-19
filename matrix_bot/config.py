"""Runtime configuration, read from environment variables (or a .env file)."""

from __future__ import annotations

from functools import cached_property
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from matrix_bot.ids import is_user_id


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Matrix account -------------------------------------------------
    matrix_homeserver: str = Field(
        description="Client-server API base URL, e.g. https://matrix.example.org"
    )
    matrix_user_id: str = Field(description="The bot's full user ID, e.g. @rolebot:example.org")
    matrix_password: str | None = None
    matrix_access_token: str | None = None

    # Comma-separated user IDs that may control the bot before any are added in the web UI.
    bot_initial_controllers: str = ""

    # --- Storage --------------------------------------------------------
    data_dir: Path = Path("/data")

    # --- Web UI ---------------------------------------------------------
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    web_base_url: str = "http://localhost:8080"
    session_days: int = 30
    login_link_minutes: int = 15

    # --- Behaviour ------------------------------------------------------
    # Outgoing writes (state events, invites, kicks, ...). 429 responses pause all requests
    # for exactly as long as the homeserver asks, so these only need to be roughly right.
    write_rate_per_second: float = Field(default=1.0, gt=0)
    write_burst: int = Field(default=10, ge=1)
    sync_timeout_seconds: int = Field(default=30, ge=0, le=120)

    reconcile_debounce_seconds: float = 5.0
    full_sweep_minutes: int = 15
    grace_days: int = 7
    max_power_level: int = 89
    # Room version for rooms the bot creates. In version 12+ the creator (the bot) has
    # unlimited power, which breaks "owners 100 > bot 90", so the default is 11.
    new_room_version: str = "11"

    log_level: str = "INFO"

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if not is_user_id(self.matrix_user_id):
            raise ValueError(f"MATRIX_USER_ID is not a valid user ID: {self.matrix_user_id!r}")
        if not (self.matrix_password or self.matrix_access_token):
            raise ValueError("Set MATRIX_ACCESS_TOKEN or MATRIX_PASSWORD")
        bad = [u for u in self.initial_controllers if not is_user_id(u)]
        if bad:
            raise ValueError(f"BOT_INITIAL_CONTROLLERS contains invalid user IDs: {bad}")
        if not 0 <= self.max_power_level < 90:
            raise ValueError("MAX_POWER_LEVEL must be between 0 and 89")
        self.matrix_homeserver = self.matrix_homeserver.rstrip("/")
        self.web_base_url = self.web_base_url.rstrip("/")
        return self

    @property
    def initial_controllers(self) -> list[str]:
        return [u.strip() for u in self.bot_initial_controllers.split(",") if u.strip()]

    @property
    def cookie_secure(self) -> bool:
        return self.web_base_url.startswith("https://")

    @cached_property
    def database_path(self) -> Path:
        return self.data_dir / "matrix-bot.db"

    @property
    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.database_path}"

    @property
    def sync_database_url(self) -> str:
        return f"sqlite:///{self.database_path}"
