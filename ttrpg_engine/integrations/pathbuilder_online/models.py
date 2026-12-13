"""Pathbuilder share configuration and status models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ShareStatus(StrEnum):
    """Status of a share retrieval attempt."""

    PENDING = "pending"
    SUCCESS = "success"
    EXPIRED = "expired"
    NOT_FOUND = "not_found"
    UNSUPPORTED_FORMAT = "unsupported_format"
    NETWORK_ERROR = "network_error"
    RATE_LIMITED = "rate_limited"
    PARSE_ERROR = "parse_error"


@dataclass(frozen=True, slots=True)
class ShareConfig:
    """Configuration for share retrieval."""

    base_url: str = "https://pathbuilder2e.com"
    timeout_seconds: int = 30
    max_retries: int = 3
    max_size_bytes: int = 10 * 1024 * 1024
    user_agent: str = "ttrpg-engine/1.0"

    def __post_init__(self) -> None:
        if not self.base_url.startswith("https://"):
            raise ValueError("base_url must use HTTPS")
        if self.timeout_seconds < 1 or self.timeout_seconds > 300:
            raise ValueError("timeout must be 1-300 seconds")
        if self.max_retries < 1 or self.max_retries > 5:
            raise ValueError("max_retries must be 1-5")
        if self.max_size_bytes < 1024:
            raise ValueError("max_size_bytes must be at least 1 KB")