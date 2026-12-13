"""Operations module for ttrpg-engine.

Provides health checks, logging redaction, backup/restore utilities,
and environment configuration for deployment and recovery.
"""

from ttrpg_engine.operations.backup import (
    BackupError,
    BackupManager,
    BackupManifest,
)
from ttrpg_engine.operations.config import (
    Environment,
    load_config,
)
from ttrpg_engine.operations.health import (
    HealthStatus,
    check_health,
    check_readiness,
)
from ttrpg_engine.operations.logging import (
    LogLevel,
    configure_logging,
    redact_sensitive,
)

__all__ = [
    "BackupError",
    "BackupManager",
    "BackupManifest",
    "Environment",
    "load_config",
    "HealthStatus",
    "check_health",
    "check_readiness",
    "LogLevel",
    "configure_logging",
    "redact_sensitive",
]