"""Authenticated typed service API."""

from ttrpg_engine.api.model import (
    API_VERSION,
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    MAX_REQUEST_BYTES,
    ApiError,
    ApiResponse,
    PaginatedEvents,
)
from ttrpg_engine.api.service import GrantedCheckExecutor, ServiceAPI

__all__ = [
    "API_VERSION",
    "ApiError",
    "ApiResponse",
    "DEFAULT_PAGE_LIMIT",
    "MAX_PAGE_LIMIT",
    "MAX_REQUEST_BYTES",
    "PaginatedEvents",
    "GrantedCheckExecutor",
    "ServiceAPI",
]
