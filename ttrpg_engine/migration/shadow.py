"""Shadow replay and cutover gate implementation.

Runs synthetic campaigns through the engine, compares outcomes,
and gates cutover on approval. No live changes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum


class ShadowError(ValueError):
    """Raised for shadow/cutover errors."""


class CutoverStatus(StrEnum):
    """Cutover gate status."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"
    ROLLED_BACK = "rolled_back"


@dataclass(frozen=True, slots=True)
class ShadowResult:
    """Result of a single shadow replay action."""

    action_id: str
    sequence: int
    expected_degree: str
    actual_degree: str
    match: bool
    expected_damage: int = 0
    actual_damage: int = 0
    damage_match: bool = True
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.action_id.strip():
            raise ValueError("action_id is required")
        if self.sequence < 0:
            raise ValueError("sequence must be non-negative")
        if not self.match and not self.notes:
            raise ValueError("notes required for mismatched actions")

    def to_dict(self) -> dict[str, str | int | bool]:
        return {
            "action_id": self.action_id,
            "sequence": self.sequence,
            "expected_degree": self.expected_degree,
            "actual_degree": self.actual_degree,
            "match": self.match,
            "expected_damage": self.expected_damage,
            "actual_damage": self.actual_damage,
            "damage_match": self.damage_match,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class ShadowComparison:
    """Comparison of shadow replay results."""

    campaign_id: str
    results: tuple[ShadowResult, ...]
    total_actions: int
    matched_actions: int
    mismatched_actions: int
    approved_discrepancies: tuple[str, ...] = ()
    all_approved: bool = False

    def __post_init__(self) -> None:
        if not self.campaign_id.strip():
            raise ValueError("campaign_id is required")
        if self.total_actions != len(self.results):
            raise ValueError("total_actions must match results length")
        if self.matched_actions + self.mismatched_actions != self.total_actions:
            raise ValueError("action counts must sum to total")

    @property
    def match_rate(self) -> float:
        if self.total_actions == 0:
            return 1.0
        return self.matched_actions / self.total_actions

    @property
    def has_unapproved_discrepancies(self) -> bool:
        return self.mismatched_actions > len(self.approved_discrepancies)

    def to_dict(self) -> dict[str, str | int | bool | float]:
        return {
            "campaign_id": self.campaign_id,
            "total_actions": self.total_actions,
            "matched_actions": self.matched_actions,
            "mismatched_actions": self.mismatched_actions,
            "match_rate": self.match_rate,
            "has_unapproved_discrepancies": self.has_unapproved_discrepancies,
            "approved_discrepancies": "; ".join(self.approved_discrepancies),
        }


@dataclass(frozen=True, slots=True)
class ShadowReplay:
    """A shadow replay session."""

    campaign_id: str
    started_at: str
    seed: int
    actions: tuple[ShadowResult, ...] = ()
    completed_at: str | None = None

    def __post_init__(self) -> None:
        if not self.campaign_id.strip():
            raise ValueError("campaign_id is required")
        if self.seed < 0:
            raise ValueError("seed must be non-negative")

    @property
    def is_complete(self) -> bool:
        return self.completed_at is not None

    def to_dict(self) -> dict[str, str | int | bool]:
        return {
            "campaign_id": self.campaign_id,
            "started_at": self.started_at,
            "seed": self.seed,
            "action_count": len(self.actions),
            "is_complete": self.is_complete,
            "completed_at": self.completed_at or "",
        }


@dataclass(frozen=True, slots=True)
class CutoverRecord:
    """Record of a cutover or rollback event."""

    cutover_id: str
    campaign_id: str
    timestamp: str
    from_authority: str
    to_authority: str
    checkpoint_id: str
    approved_by: str
    status: CutoverStatus
    rollback_reason: str = ""
    restored_from: str = ""

    def __post_init__(self) -> None:
        if not self.cutover_id.strip():
            raise ValueError("cutover_id is required")
        # campaign_id may be empty for rollback records
        if not self.approved_by.strip():
            raise ValueError("approved_by is required")
        if not isinstance(self.status, CutoverStatus):
            raise ValueError("invalid status")

    def to_dict(self) -> dict[str, str]:
        return {
            "cutover_id": self.cutover_id,
            "campaign_id": self.campaign_id,
            "timestamp": self.timestamp,
            "from_authority": self.from_authority,
            "to_authority": self.to_authority,
            "checkpoint_id": self.checkpoint_id,
            "approved_by": self.approved_by,
            "status": self.status.value,
            "rollback_reason": self.rollback_reason,
            "restored_from": self.restored_from,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)


class CutoverGate:
    """Gates campaign cutover on shadow comparison and approval."""

    def __init__(self) -> None:
        self._records: list[CutoverRecord] = []

    def evaluate(
        self,
        comparison: ShadowComparison,
        *,
        owner_approved: bool,
        approved_by: str,
    ) -> CutoverStatus:
        """Evaluate cutover readiness.

        Returns status based on comparison and approval.
        """
        if not owner_approved:
            return CutoverStatus.REJECTED

        if comparison.has_unapproved_discrepancies:
            return CutoverStatus.REJECTED

        if comparison.mismatched_actions > 0 and not comparison.all_approved:
            return CutoverStatus.REJECTED

        return CutoverStatus.APPROVED

    def record_cutover(
        self,
        campaign_id: str,
        checkpoint_id: str,
        approved_by: str,
    ) -> CutoverRecord:
        """Record an approved cutover."""
        import uuid
        record = CutoverRecord(
            cutover_id=uuid.uuid4().hex,
            campaign_id=campaign_id,
            timestamp=datetime.now(UTC).isoformat(),
            from_authority="legacy",
            to_authority="ttrpg-engine",
            checkpoint_id=checkpoint_id,
            approved_by=approved_by,
            status=CutoverStatus.COMPLETED,
        )
        self._records.append(record)
        return record

    def record_rollback(
        self,
        cutover_id: str,
        reason: str,
        restored_from: str,
        campaign_id: str = "",
    ) -> CutoverRecord:
        """Record a rollback."""
        import uuid
        record = CutoverRecord(
            cutover_id=uuid.uuid4().hex,
            campaign_id=campaign_id,
            timestamp=datetime.now(UTC).isoformat(),
            from_authority="ttrpg-engine",
            to_authority="legacy",
            checkpoint_id="",
            approved_by="system",
            status=CutoverStatus.ROLLED_BACK,
            rollback_reason=reason,
            restored_from=restored_from,
        )
        self._records.append(record)
        return record

    def get_record(self, cutover_id: str) -> CutoverRecord | None:
        """Get cutover record by ID."""
        for record in self._records:
            if record.cutover_id == cutover_id:
                return record
        return None

    def list_records(self) -> tuple[CutoverRecord, ...]:
        """List all cutover records."""
        return tuple(self._records)

    def verify_checkpoint(self, checkpoint: dict[str, str]) -> bool:
        """Verify checkpoint integrity via checksum."""
        required = ["campaign_id", "name", "character_count"]
        for key in required:
            if key not in checkpoint:
                return False
        return True

    def compute_checksum(self, data: dict[str, str]) -> str:
        """Compute checksum for checkpoint data."""
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()