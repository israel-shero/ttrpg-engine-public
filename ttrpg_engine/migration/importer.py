"""Legacy data import models for migration.

Read-only import from owner-authorized sources. No live changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class ImportSource(StrEnum):
    """Source of legacy import data."""

    DASHBOARD = "dashboard"
    GM_LEDGER = "gm_ledger"
    TRANSCRIPT = "transcript"
    PATHBUILDER = "pathbuilder"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class LegacyCharacter:
    """Character data from legacy source."""

    character_id: str
    name: str
    level: int
    ancestry: str
    class_name: str
    background: str
    attributes: dict[str, int]
    hp: int
    max_hp: int
    ac: int
    speed: int
    resources: dict[str, int] = field(default_factory=dict)
    conditions: tuple[str, ...] = ()
    source: ImportSource = ImportSource.MANUAL
    source_version: str = "unknown"
    provenance: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.character_id.strip():
            raise ValueError("character_id is required")
        if not self.name.strip():
            raise ValueError("name is required")
        if not 1 <= self.level <= 20:
            raise ValueError("level must be 1-20")


@dataclass(frozen=True, slots=True)
class LegacyEvent:
    """Event from legacy transcript/index."""

    event_id: str
    sequence: int
    event_type: str
    actor_id: str
    timestamp: str
    payload: dict[str, str]
    is_verified: bool = False
    is_fabricated: bool = False
    source: ImportSource = ImportSource.TRANSCRIPT
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.event_id.strip():
            raise ValueError("event_id is required")
        if self.sequence < 0:
            raise ValueError("sequence must be non-negative")
        if not self.event_type.strip():
            raise ValueError("event_type is required")


@dataclass(frozen=True, slots=True)
class LegacyCampaign:
    """Complete legacy campaign snapshot."""

    campaign_id: str
    name: str
    gm_name: str
    characters: tuple[LegacyCharacter, ...]
    events: tuple[LegacyEvent, ...]
    current_scene: str = ""
    pending_decisions: tuple[str, ...] = ()
    hidden_clocks: dict[str, int] = field(default_factory=dict)
    source: ImportSource = ImportSource.MANUAL
    imported_at: str = ""
    source_gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.campaign_id.strip():
            raise ValueError("campaign_id is required")
        if not self.name.strip():
            raise ValueError("name is required")


@dataclass(frozen=True, slots=True)
class LegacyImport:
    """Container for all imported legacy data."""

    campaign: LegacyCampaign
    dashboard_data: dict[str, str] | None = None
    gm_ledger_data: dict[str, str] | None = None
    transcript_records: tuple[LegacyEvent, ...] = ()
    pathbuilder_characters: tuple[LegacyCharacter, ...] = ()
    import_timestamp: str = ""
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.campaign, LegacyCampaign):
            raise ValueError("campaign is required")

    @property
    def has_conflicts(self) -> bool:
        """Check if import has any data conflicts."""
        return len(self.warnings) > 0

    @property
    def total_events(self) -> int:
        """Total events across all sources."""
        return len(self.campaign.events) + len(self.transcript_records)