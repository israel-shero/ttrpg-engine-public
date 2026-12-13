"""Health check endpoints for ttrpg-engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class HealthStatus(StrEnum):
    """Health check status."""

    OK = "ok"
    UNREADY = "unready"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class HealthResult:
    """Result of a health check."""

    status: HealthStatus
    timestamp: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "timestamp": self.timestamp,
            "details": self.details,
        }


def check_health() -> HealthResult:
    """Liveness check: process is running."""
    return HealthResult(
        status=HealthStatus.OK,
        timestamp=datetime.now(UTC).isoformat(),
        details={"uptime": "running"},
    )


def check_readiness(repository: Any, *, campaign_id: str = "__health_check__") -> HealthResult:
    """Readiness check: database is reachable."""
    try:
        with repository.transaction() as tx:
            tx.campaign_revision(campaign_id)
        return HealthResult(
            status=HealthStatus.OK,
            timestamp=datetime.now(UTC).isoformat(),
            details={"database": "reachable"},
        )
    except Exception as exc:
        return HealthResult(
            status=HealthStatus.UNREADY,
            timestamp=datetime.now(UTC).isoformat(),
            details={"database": "unreachable", "error": str(exc)},
        )
