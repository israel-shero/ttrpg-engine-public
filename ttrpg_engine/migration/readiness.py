"""Read-only preparation gate for a restricted campaign shadow checkpoint."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from ttrpg_engine.migration.importer import ImportSource, LegacyCampaign, LegacyCharacter, LegacyImport
from ttrpg_engine.migration.reconcile import reconcile_campaign
from ttrpg_engine.migration.shadow import ShadowComparison

_SOURCE_TYPES = (ImportSource.DASHBOARD, ImportSource.GM_LEDGER, ImportSource.TRANSCRIPT, ImportSource.PATHBUILDER)
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ShadowReadiness:
    """Safe report containing categories and counts, without private state."""

    blockers: tuple[str, ...]
    historical_unverified: int
    historical_fabricated: int

    @property
    def ready_for_owner_review(self) -> bool:
        return not self.blockers


def _build_fields(character: LegacyCharacter) -> tuple[object, ...]:
    return (character.level, character.ancestry, character.class_name, character.background,
            character.attributes, character.max_hp)


def _same_checkpoint(expected: LegacyCampaign, actual: LegacyCampaign) -> bool:
    if expected.campaign_id != actual.campaign_id:
        return False
    if (expected.current_scene, expected.pending_decisions, expected.hidden_clocks) != (
        actual.current_scene, actual.pending_decisions, actual.hidden_clocks,
    ):
        return False
    expected_characters = {character.character_id: character for character in expected.characters}
    actual_characters = {character.character_id: character for character in actual.characters}
    return (len(expected_characters) == len(expected.characters)
            and len(actual_characters) == len(actual.characters)
            and expected_characters == actual_characters and expected.events == actual.events)


def assess_shadow_readiness(
    legacy: LegacyImport,
    *,
    source_digests: Mapping[ImportSource, str],
    shadow: LegacyCampaign | None = None,
    replay: ShadowComparison | None = None,
    restored: LegacyCampaign | None = None,
) -> ShadowReadiness:
    """Check supplied independent evidence. This function cannot change authority."""
    baseline = legacy.campaign
    blockers: list[str] = []
    if any(not _SHA256.fullmatch(source_digests.get(source, "")) for source in _SOURCE_TYPES):
        blockers.append("source_provenance_incomplete")
    if legacy.warnings or baseline.source_gaps or not baseline.current_scene.strip():
        blockers.append("unresolved_source_gaps")
    active = {character.character_id: character for character in baseline.characters}
    builds = {character.character_id: character for character in legacy.pathbuilder_characters}
    if (not active or len(active) != len(baseline.characters)
            or len(builds) != len(legacy.pathbuilder_characters)
            or active.keys() != builds.keys()
            or any(build.source is not ImportSource.PATHBUILDER
                   or not build.source_version.strip() or build.source_version == "unknown"
                   for build in builds.values())):
        blockers.append("native_build_evidence_incomplete")
    elif any(_build_fields(character) != _build_fields(builds[actor_id])
             for actor_id, character in active.items()):
        blockers.append("native_build_discrepancy")

    history = baseline.events
    if len({event.event_id for event in history}) != len(history):
        blockers.append("historical_event_identity_conflict")
    if shadow is None or shadow is baseline:
        blockers.append("independent_shadow_checkpoint_required")
    elif (shadow.source_gaps or not _same_checkpoint(baseline, shadow)
          or reconcile_campaign(legacy, shadow).cutover_blocked):
        blockers.append("shadow_checkpoint_discrepancy")

    if (replay is None or replay.campaign_id != baseline.campaign_id or not replay.results
            or len({action.action_id for action in replay.results}) != len(replay.results)
            or tuple(action.sequence for action in replay.results) !=
            tuple(sorted({action.sequence for action in replay.results}))
            or replay.mismatched_actions
            or any(not action.match or not action.damage_match
                   or action.expected_degree != action.actual_degree
                   or action.expected_damage != action.actual_damage for action in replay.results)):
        blockers.append("shadow_replay_not_verified")
    if (shadow is None or restored is None or restored is shadow or restored is baseline
            or restored.source_gaps or not _same_checkpoint(shadow, restored)):
        blockers.append("restore_not_verified")

    return ShadowReadiness(
        tuple(blockers),
        sum(not event.is_verified for event in history),
        sum(event.is_fabricated for event in history),
    )
