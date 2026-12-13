"""Reconciliation logic for migration.

Produces proposed checkpoint without making live changes.
Conflicts stop cutover.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from ttrpg_engine.migration.compare import ComparisonResult, compare_campaigns
from ttrpg_engine.migration.importer import LegacyCampaign, LegacyImport


class ReconciliationStatus(StrEnum):
    """Status of reconciliation."""

    READY = "ready"
    CONFLICTS_FOUND = "conflicts_found"
    MISSING_DATA = "missing_data"
    VERIFICATION_REQUIRED = "verification_required"


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Result of campaign reconciliation."""

    campaign_id: str
    status: ReconciliationStatus
    comparison: ComparisonResult
    proposed_checkpoint: dict[str, str]
    cutover_blocked: bool
    cutover_reasons: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    reconciled_at: str = ""

    def __post_init__(self) -> None:
        if not self.campaign_id.strip():
            raise ValueError("campaign_id is required")
        if not isinstance(self.status, ReconciliationStatus):
            raise ValueError("invalid status")
        if self.cutover_blocked and not self.cutover_reasons:
            raise ValueError("cutover_reasons required when blocked")

    @property
    def can_cutover(self) -> bool:
        return not self.cutover_blocked and self.status == ReconciliationStatus.READY

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "campaign_id": self.campaign_id,
            "status": self.status.value,
            "cutover_blocked": self.cutover_blocked,
            "cutover_reasons": "; ".join(self.cutover_reasons),
            "warnings": "; ".join(self.warnings),
            "reconciled_at": self.reconciled_at,
        }


def _build_checkpoint(legacy: LegacyImport) -> dict[str, str]:
    """Build proposed checkpoint from legacy import."""
    campaign = legacy.campaign
    checkpoint: dict[str, str] = {
        "campaign_id": campaign.campaign_id,
        "name": campaign.name,
        "gm_name": campaign.gm_name,
        "scene": campaign.current_scene,
        "character_count": str(len(campaign.characters)),
        "event_count": str(len(campaign.events)),
        "source": campaign.source.value,
        "imported_at": legacy.import_timestamp or datetime.now(UTC).isoformat(),
    }

    # Add pending decisions
    if campaign.pending_decisions:
        checkpoint["pending_decisions"] = "; ".join(campaign.pending_decisions)

    # Add hidden clock info (without revealing values)
    if campaign.hidden_clocks:
        checkpoint["hidden_clock_count"] = str(len(campaign.hidden_clocks))

    # Add source gaps
    if campaign.source_gaps:
        checkpoint["source_gaps"] = "; ".join(campaign.source_gaps)

    return checkpoint


def reconcile_campaign(
    legacy: LegacyImport,
    target: LegacyCampaign | None = None,
) -> ReconciliationResult:
    """Reconcile legacy import against target campaign.

    Produces proposed checkpoint. Does not modify any data.
    Conflicts block cutover.
    """
    source = legacy.campaign

    # If no target, compare against self (for validation)
    if target is None:
        target = source

    # Compare
    comparison = compare_campaigns(source, target)

    # Determine status and cutover
    cutover_reasons: list[str] = []
    warnings: list[str] = list(comparison.warnings)

    if comparison.has_conflicts:
        status = ReconciliationStatus.CONFLICTS_FOUND
        cutover_reasons.append(f"{comparison.conflict_count} conflicts detected")
    elif comparison.warnings:
        status = ReconciliationStatus.MISSING_DATA
        cutover_reasons.append("missing data warnings")
    else:
        status = ReconciliationStatus.READY

    # Check for unverified/fabricated rolls
    unverified_count = sum(
        1 for c in comparison.conflicts
        if c.conflict_type and "unverified" in c.conflict_type.value
    )
    if unverified_count > 0:
        warnings.append(f"{unverified_count} unverified rolls found")
        if status == ReconciliationStatus.READY:
            status = ReconciliationStatus.VERIFICATION_REQUIRED

    # Check source gaps
    if source.source_gaps:
        cutover_reasons.append(f"{len(source.source_gaps)} source gaps")

    # Build checkpoint
    checkpoint = _build_checkpoint(legacy)

    return ReconciliationResult(
        campaign_id=source.campaign_id,
        status=status,
        comparison=comparison,
        proposed_checkpoint=checkpoint,
        cutover_blocked=len(cutover_reasons) > 0,
        cutover_reasons=tuple(cutover_reasons),
        warnings=tuple(warnings),
        reconciled_at=datetime.now(UTC).isoformat(),
    )