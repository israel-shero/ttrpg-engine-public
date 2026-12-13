"""Typed contracts, pagination, limits, and error envelopes for the service API."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

API_VERSION = "v1"
MAX_REQUEST_BYTES = 65_536
DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class ApiError:
    """Safe, structured API error without stack traces or internal details."""

    status_code: int
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ApiResponse:
    """Versioned typed API response envelope."""

    api_version: str
    status_code: int
    ok: bool
    data: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    error: ApiError | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.data, MappingProxyType):
            object.__setattr__(self, "data", MappingProxyType(dict(self.data)))


@dataclass(frozen=True, slots=True)
class PaginatedEvents:
    """Paginated event slice with opaque integer cursor."""

    items: tuple[Mapping[str, Any], ...]
    next_cursor: int | None
    limit: int
