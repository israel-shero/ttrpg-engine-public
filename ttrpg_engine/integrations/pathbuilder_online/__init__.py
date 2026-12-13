"""Pathbuilder 2e online share retrieval.

Verifies developer-supported share ID and JSON access contract.
Reuses PB-01 parsing and INT-01 transport. File export fallback.
No hidden endpoints, browser tokens, ID enumeration or writeback.
"""

from ttrpg_engine.integrations.pathbuilder_online.client import (
    PathbuilderOnlineClient,
    ShareError,
    ShareResult,
)
from ttrpg_engine.integrations.pathbuilder_online.models import (
    ShareConfig,
    ShareStatus,
)

__all__ = [
    "PathbuilderOnlineClient",
    "ShareError",
    "ShareResult",
    "ShareConfig",
    "ShareStatus",
]