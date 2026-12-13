"""Environment configuration for ttrpg-engine."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum


class Environment(StrEnum):
    """Deployment environment."""

    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"


@dataclass(frozen=True, slots=True)
class Config:
    """Validated runtime configuration."""

    environment: Environment
    database_url: str
    log_level: str
    rate_limit_per_minute: int
    rate_limit_per_hour: int
    max_campaigns: int
    backup_enabled: bool

    def __post_init__(self) -> None:
        if not isinstance(self.environment, Environment):
            raise ValueError("invalid environment")
        if not self.database_url.strip():
            raise ValueError("database_url is required")
        if self.rate_limit_per_minute < 1:
            raise ValueError("rate_limit_per_minute must be positive")
        if self.rate_limit_per_hour < self.rate_limit_per_minute:
            raise ValueError("hourly limit must be >= per-minute limit")


def load_config() -> Config:
    """Load configuration from environment variables."""
    env_str = os.environ.get("TTRPG_ENV", "development")
    try:
        environment = Environment(env_str)
    except ValueError:
        environment = Environment.DEVELOPMENT

    database_url = os.environ.get(
        "TTRPG_DATABASE_URL",
        "sqlite:///ttrpg.db" if environment == Environment.DEVELOPMENT else "",
    )
    if not database_url and environment != Environment.DEVELOPMENT:
        raise ValueError("TTRPG_DATABASE_URL required for staging/production")

    log_level = os.environ.get("TTRPG_LOG_LEVEL", "INFO" if environment == Environment.PRODUCTION else "DEBUG")
    rate_min = int(os.environ.get("TTRPG_RATE_LIMIT_MIN", "100"))
    rate_hour = int(os.environ.get("TTRPG_RATE_LIMIT_HOUR", "1000"))
    max_campaigns = int(os.environ.get("TTRPG_MAX_CAMPAIGNS", "100"))
    backup_enabled = os.environ.get("TTRPG_BACKUP_ENABLED", "true").lower() == "true"

    return Config(
        environment=environment,
        database_url=database_url,
        log_level=log_level,
        rate_limit_per_minute=rate_min,
        rate_limit_per_hour=rate_hour,
        max_campaigns=max_campaigns,
        backup_enabled=backup_enabled,
    )