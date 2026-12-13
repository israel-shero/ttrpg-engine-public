"""Comparison logic for migration reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from ttrpg_engine.migration.importer import LegacyCampaign, LegacyCharacter, LegacyEvent


class ConflictType(StrEnum):
    """Types of conflicts detected during comparison."""

    VERSION_MISMATCH = "version_mismatch"
    MISSING_DATA = "missing_data"
    CONFLICTING_VALUES = "conflicting_values"
    UNVERIFIED_ROLL = "unverified_roll"
    FABRICATED_ROLL = "fabricated_roll"
    PROVENANCE_GAP = "provenance_gap"
    RESOURCE_MISMATCH = "resource_mismatch"
    POSITION_MISMATCH = "position_mismatch"


@dataclass(frozen=True, slots=True)
class FieldComparison:
    """Comparison result for a single field."""

    field_name: str
    source_value: str | None
    target_value: str | None
    match: bool
    conflict_type: ConflictType | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if not self.field_name.strip():
            raise ValueError("field_name is required")
        if not self.match and self.conflict_type is None:
            raise ValueError("conflict_type required for non-matching fields")


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    """Result of comparing two campaign snapshots."""

    campaign_id: str
    character_comparisons: tuple[tuple[str, tuple[FieldComparison, ...]], ...]
    event_comparisons: tuple[tuple[str, FieldComparison], ...]
    overall_match: bool
    conflicts: tuple[FieldComparison, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.campaign_id.strip():
            raise ValueError("campaign_id is required")

    @property
    def has_conflicts(self) -> bool:
        return len(self.conflicts) > 0

    @property
    def conflict_count(self) -> int:
        return len(self.conflicts)


def _compare_character(
    source: LegacyCharacter,
    target: LegacyCharacter,
) -> tuple[FieldComparison, ...]:
    """Compare two character snapshots."""
    comparisons: list[FieldComparison] = []

    fields = [
        ("name", source.name, target.name),
        ("level", str(source.level), str(target.level)),
        ("ancestry", source.ancestry, target.ancestry),
        ("class", source.class_name, target.class_name),
        ("background", source.background, target.background),
        ("hp", str(source.hp), str(target.hp)),
        ("max_hp", str(source.max_hp), str(target.max_hp)),
        ("ac", str(source.ac), str(target.ac)),
        ("speed", str(source.speed), str(target.speed)),
    ]

    for field_name, source_val, target_val in fields:
        match = source_val == target_val
        conflict_type = None if match else ConflictType.CONFLICTING_VALUES
        comparisons.append(FieldComparison(
            field_name=field_name,
            source_value=source_val,
            target_value=target_val,
            match=match,
            conflict_type=conflict_type,
        ))

    # Compare attributes
    for attr in ("strength", "dexterity", "constitution", "intelligence", "wisdom", "charisma"):
        source_val = str(source.attributes.get(attr, 0))
        target_val = str(target.attributes.get(attr, 0))
        match = source_val == target_val
        comparisons.append(FieldComparison(
            field_name=f"attribute.{attr}",
            source_value=source_val,
            target_value=target_val,
            match=match,
            conflict_type=None if match else ConflictType.CONFLICTING_VALUES,
        ))

    # Compare resources
    for resource in set(source.resources.keys()) | set(target.resources.keys()):
        source_val = str(source.resources.get(resource, 0))
        target_val = str(target.resources.get(resource, 0))
        match = source_val == target_val
        comparisons.append(FieldComparison(
            field_name=f"resource.{resource}",
            source_value=source_val,
            target_value=target_val,
            match=match,
            conflict_type=None if match else ConflictType.RESOURCE_MISMATCH,
        ))

    return tuple(comparisons)


def _compare_events(
    source_events: tuple[LegacyEvent, ...],
    target_events: tuple[LegacyEvent, ...],
) -> tuple[tuple[str, FieldComparison], ...]:
    """Compare event streams."""
    comparisons: list[tuple[str, FieldComparison]] = []

    source_by_id = {e.event_id: e for e in source_events}
    target_by_id = {e.event_id: e for e in target_events}

    all_ids = set(source_by_id.keys()) | set(target_by_id.keys())

    for event_id in sorted(all_ids):
        source = source_by_id.get(event_id)
        target = target_by_id.get(event_id)

        if source is None:
            comparisons.append((event_id, FieldComparison(
                field_name="event.exists",
                source_value=None,
                target_value="present",
                match=False,
                conflict_type=ConflictType.MISSING_DATA,
                note="event in target but not source",
            )))
        elif target is None:
            comparisons.append((event_id, FieldComparison(
                field_name="event.exists",
                source_value="present",
                target_value=None,
                match=False,
                conflict_type=ConflictType.MISSING_DATA,
                note="event in source but not target",
            )))
        else:
            # Check verification status
            if source.is_fabricated != target.is_fabricated:
                comparisons.append((event_id, FieldComparison(
                    field_name="event.verified",
                    source_value=str(source.is_fabricated),
                    target_value=str(target.is_fabricated),
                    match=False,
                    conflict_type=ConflictType.FABRICATED_ROLL,
                    note="verification status mismatch",
                )))
            elif not source.is_verified and not target.is_verified:
                comparisons.append((event_id, FieldComparison(
                    field_name="event.verified",
                    source_value="unverified",
                    target_value="unverified",
                    match=True,
                    conflict_type=ConflictType.UNVERIFIED_ROLL,
                    note="both unverified",
                )))

    return tuple(comparisons)


def compare_campaigns(
    source: LegacyCampaign,
    target: LegacyCampaign,
) -> ComparisonResult:
    """Compare two campaign snapshots for migration.

    Returns detailed comparison with conflicts. Does not modify either snapshot.
    """
    if source.campaign_id != target.campaign_id:
        raise ValueError("campaign IDs must match")

    character_comparisons: list[tuple[str, tuple[FieldComparison, ...]]] = []
    all_conflicts: list[FieldComparison] = []
    warnings: list[str] = []

    source_chars = {c.character_id: c for c in source.characters}
    target_chars = {c.character_id: c for c in target.characters}

    for char_id in set(source_chars.keys()) | set(target_chars.keys()):
        source_char = source_chars.get(char_id)
        target_char = target_chars.get(char_id)

        if source_char is None:
            warnings.append(f"character {char_id} in target but not source")
            all_conflicts.append(FieldComparison(
                field_name=f"character.{char_id}.exists",
                source_value=None,
                target_value="present",
                match=False,
                conflict_type=ConflictType.MISSING_DATA,
                note="character in target but not source",
            ))
            continue
        if target_char is None:
            warnings.append(f"character {char_id} in source but not target")
            all_conflicts.append(FieldComparison(
                field_name=f"character.{char_id}.exists",
                source_value="present",
                target_value=None,
                match=False,
                conflict_type=ConflictType.MISSING_DATA,
                note="character in source but not target",
            ))
            continue

        comparisons = _compare_character(source_char, target_char)
        character_comparisons.append((char_id, comparisons))
        all_conflicts.extend(c for c in comparisons if not c.match)

    event_comparisons = _compare_events(source.events, target.events)
    all_conflicts.extend(c for _, c in event_comparisons if not c.match)

    # Check for source gaps
    if source.source_gaps:
        warnings.extend(f"source gap: {gap}" for gap in source.source_gaps)

    return ComparisonResult(
        campaign_id=source.campaign_id,
        character_comparisons=tuple(character_comparisons),
        event_comparisons=event_comparisons,
        overall_match=len(all_conflicts) == 0,
        conflicts=tuple(all_conflicts),
        warnings=tuple(warnings),
    )