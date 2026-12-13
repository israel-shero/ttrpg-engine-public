"""Campaign migration and reconciliation tool.

Read-only import from owner-authorized sources:
- Current dashboard (public player view)
- GM ledger (private state)
- Transcript/index (continuity archive)
- Pathbuilder files (character data)

Compares versions and provenance. Marks historical fabricated/unverified rolls
without rerolling or upgrading them to receipts. Produces conflict report and
proposed checkpoint. No live changes.
"""

from ttrpg_engine.migration.compare import (
    ComparisonResult,
    ConflictType,
    FieldComparison,
    compare_campaigns,
)
from ttrpg_engine.migration.importer import (
    ImportSource,
    LegacyCampaign,
    LegacyCharacter,
    LegacyEvent,
    LegacyImport,
)
from ttrpg_engine.migration.reconcile import (
    ReconciliationResult,
    ReconciliationStatus,
    reconcile_campaign,
)

__all__ = [
    "ComparisonResult",
    "ConflictType",
    "FieldComparison",
    "compare_campaigns",
    "ImportSource",
    "LegacyCampaign",
    "LegacyCharacter",
    "LegacyEvent",
    "LegacyImport",
    "ReconciliationResult",
    "ReconciliationStatus",
    "reconcile_campaign",
]