"""Tests for campaign migration and reconciliation (MIG-01)."""

from __future__ import annotations

import unittest

from ttrpg_engine.migration import (
    ConflictType,
    FieldComparison,
    ImportSource,
    LegacyCampaign,
    LegacyCharacter,
    LegacyEvent,
    LegacyImport,
    ReconciliationResult,
    ReconciliationStatus,
    compare_campaigns,
    reconcile_campaign,
)


def _make_character(
    char_id: str = "char-1",
    name: str = "Hero",
    level: int = 5,
    hp: int = 40,
    max_hp: int = 50,
) -> LegacyCharacter:
    return LegacyCharacter(
        character_id=char_id,
        name=name,
        level=level,
        ancestry="Human",
        class_name="Fighter",
        background="Soldier",
        attributes={"strength": 16, "dexterity": 14, "constitution": 12, "intelligence": 10, "wisdom": 8, "charisma": 10},
        hp=hp,
        max_hp=max_hp,
        ac=18,
        speed=25,
        resources={"focus_points": 1, "hero_points": 1},
        source=ImportSource.PATHBUILDER,
        source_version="1.0",
    )


def _make_event(
    event_id: str = "evt-1",
    sequence: int = 1,
    event_type: str = "check",
    verified: bool = True,
    fabricated: bool = False,
) -> LegacyEvent:
    return LegacyEvent(
        event_id=event_id,
        sequence=sequence,
        event_type=event_type,
        actor_id="char-1",
        timestamp="2026-01-01T00:00:00Z",
        payload={"action": "strike"},
        is_verified=verified,
        is_fabricated=fabricated,
    )


def _make_campaign(
    campaign_id: str = "camp-1",
    characters: tuple[LegacyCharacter, ...] | None = None,
    events: tuple[LegacyEvent, ...] | None = None,
    source_gaps: tuple[str, ...] = (),
) -> LegacyCampaign:
    return LegacyCampaign(
        campaign_id=campaign_id,
        name="Test Campaign",
        gm_name="GM",
        characters=characters if characters is not None else (_make_character(),),
        events=events if events is not None else (_make_event(),),
        current_scene="tavern",
        pending_decisions=("which path?",),
        source=ImportSource.DASHBOARD,
        source_gaps=source_gaps,
    )


class TestLegacyModels(unittest.TestCase):
    def test_character_creation(self) -> None:
        char = _make_character()
        self.assertEqual(char.character_id, "char-1")
        self.assertEqual(char.level, 5)
        self.assertEqual(char.hp, 40)

    def test_character_requires_id(self) -> None:
        with self.assertRaises(ValueError):
            LegacyCharacter(
                character_id="",
                name="Hero",
                level=1,
                ancestry="Human",
                class_name="Fighter",
                background="Soldier",
                attributes={},
                hp=10,
                max_hp=10,
                ac=10,
                speed=25,
            )

    def test_character_level_bounds(self) -> None:
        with self.assertRaises(ValueError):
            _make_character(level=0)
        with self.assertRaises(ValueError):
            _make_character(level=21)

    def test_event_creation(self) -> None:
        evt = _make_event()
        self.assertEqual(evt.event_id, "evt-1")
        self.assertTrue(evt.is_verified)
        self.assertFalse(evt.is_fabricated)

    def test_event_requires_id(self) -> None:
        with self.assertRaises(ValueError):
            LegacyEvent(
                event_id="",
                sequence=0,
                event_type="check",
                actor_id="char-1",
                timestamp="2026-01-01T00:00:00Z",
                payload={},
            )

    def test_campaign_creation(self) -> None:
        camp = _make_campaign()
        self.assertEqual(camp.campaign_id, "camp-1")
        self.assertEqual(len(camp.characters), 1)
        self.assertEqual(len(camp.events), 1)

    def test_campaign_requires_id(self) -> None:
        with self.assertRaises(ValueError):
            LegacyCampaign(
                campaign_id="",
                name="Test",
                gm_name="GM",
                characters=(),
                events=(),
            )

    def test_legacy_import(self) -> None:
        camp = _make_campaign()
        imp = LegacyImport(campaign=camp)
        self.assertEqual(imp.total_events, 1)
        self.assertFalse(imp.has_conflicts)

    def test_legacy_import_with_warnings(self) -> None:
        camp = _make_campaign()
        imp = LegacyImport(campaign=camp, warnings=("warning1",))
        self.assertTrue(imp.has_conflicts)


class TestComparison(unittest.TestCase):
    def test_compare_identical_campaigns(self) -> None:
        camp = _make_campaign()
        result = compare_campaigns(camp, camp)
        self.assertTrue(result.overall_match)
        self.assertFalse(result.has_conflicts)
        self.assertEqual(result.conflict_count, 0)

    def test_compare_different_hp(self) -> None:
        source = _make_campaign(characters=(_make_character(hp=40),))
        target = _make_campaign(characters=(_make_character(hp=30),))
        result = compare_campaigns(source, target)
        self.assertFalse(result.overall_match)
        self.assertTrue(result.has_conflicts)
        self.assertTrue(any(
            c.field_name == "hp" and c.conflict_type == ConflictType.CONFLICTING_VALUES
            for c in result.conflicts
        ))

    def test_compare_different_level(self) -> None:
        source = _make_campaign(characters=(_make_character(level=5),))
        target = _make_campaign(characters=(_make_character(level=3),))
        result = compare_campaigns(source, target)
        self.assertFalse(result.overall_match)
        self.assertTrue(any(c.field_name == "level" for c in result.conflicts))

    def test_compare_missing_character(self) -> None:
        source = _make_campaign(characters=(_make_character(),))
        target = _make_campaign(characters=())
        result = compare_campaigns(source, target)
        self.assertFalse(result.overall_match)
        self.assertTrue(any("not source" in w or "not target" in w for w in result.warnings))

    def test_compare_unverified_events(self) -> None:
        source = _make_campaign(events=(_make_event(verified=False),))
        target = _make_campaign(events=(_make_event(verified=False),))
        result = compare_campaigns(source, target)
        # Both unverified is a match but with conflict type
        self.assertTrue(any(
            c.conflict_type == ConflictType.UNVERIFIED_ROLL
            for _, c in result.event_comparisons
        ))

    def test_compare_fabricated_events(self) -> None:
        source = _make_campaign(events=(_make_event(fabricated=True),))
        target = _make_campaign(events=(_make_event(fabricated=False),))
        result = compare_campaigns(source, target)
        self.assertTrue(any(
            c.conflict_type == ConflictType.FABRICATED_ROLL
            for c in result.conflicts
        ))

    def test_compare_different_campaign_ids(self) -> None:
        source = _make_campaign(campaign_id="camp-1")
        target = _make_campaign(campaign_id="camp-2")
        with self.assertRaises(ValueError):
            compare_campaigns(source, target)

    def test_field_comparison_validation(self) -> None:
        with self.assertRaises(ValueError):
            FieldComparison(
                field_name="",
                source_value="a",
                target_value="b",
                match=False,
                conflict_type=ConflictType.CONFLICTING_VALUES,
            )

        with self.assertRaises(ValueError):
            FieldComparison(
                field_name="test",
                source_value="a",
                target_value="b",
                match=False,
                conflict_type=None,
            )


class TestReconciliation(unittest.TestCase):
    def test_reconcile_ready(self) -> None:
        camp = _make_campaign()
        imp = LegacyImport(campaign=camp)
        result = reconcile_campaign(imp)
        self.assertEqual(result.status, ReconciliationStatus.READY)
        self.assertFalse(result.cutover_blocked)
        self.assertTrue(result.can_cutover)

    def test_reconcile_with_conflicts(self) -> None:
        source = _make_campaign(characters=(_make_character(hp=40),))
        target = _make_campaign(characters=(_make_character(hp=30),))
        imp = LegacyImport(campaign=source)
        result = reconcile_campaign(imp, target)
        self.assertEqual(result.status, ReconciliationStatus.CONFLICTS_FOUND)
        self.assertTrue(result.cutover_blocked)
        self.assertFalse(result.can_cutover)
        self.assertTrue(len(result.cutover_reasons) > 0)

    def test_reconcile_with_source_gaps(self) -> None:
        camp = _make_campaign(source_gaps=("missing session 3",))
        imp = LegacyImport(campaign=camp)
        result = reconcile_campaign(imp)
        self.assertTrue(result.cutover_blocked)
        self.assertTrue(any("source gap" in r for r in result.cutover_reasons))

    def test_reconcile_with_unverified(self) -> None:
        source = _make_campaign(events=(_make_event(verified=False, fabricated=True),))
        target = _make_campaign(events=(_make_event(verified=True, fabricated=False),))
        imp = LegacyImport(campaign=source)
        result = reconcile_campaign(imp, target)
        self.assertTrue(result.cutover_blocked)

    def test_proposed_checkpoint(self) -> None:
        camp = _make_campaign()
        imp = LegacyImport(campaign=camp, import_timestamp="2026-01-01T00:00:00Z")
        result = reconcile_campaign(imp)
        checkpoint = result.proposed_checkpoint
        self.assertEqual(checkpoint["campaign_id"], "camp-1")
        self.assertEqual(checkpoint["name"], "Test Campaign")
        self.assertIn("character_count", checkpoint)
        self.assertIn("event_count", checkpoint)

    def test_reconciliation_result_validation(self) -> None:
        camp = _make_campaign()
        imp = LegacyImport(campaign=camp)
        result = reconcile_campaign(imp)

        with self.assertRaises(ValueError):
            ReconciliationResult(
                campaign_id="",
                status=ReconciliationStatus.READY,
                comparison=result.comparison,
                proposed_checkpoint={},
                cutover_blocked=False,
                cutover_reasons=(),
            )

        with self.assertRaises(ValueError):
            ReconciliationResult(
                campaign_id="camp-1",
                status=ReconciliationStatus.READY,
                comparison=result.comparison,
                proposed_checkpoint={},
                cutover_blocked=True,
                cutover_reasons=(),
            )

    def test_reconciliation_to_dict(self) -> None:
        camp = _make_campaign()
        imp = LegacyImport(campaign=camp)
        result = reconcile_campaign(imp)
        data = result.to_dict()
        self.assertEqual(data["campaign_id"], "camp-1")
        self.assertEqual(data["status"], "ready")
        self.assertFalse(data["cutover_blocked"])


class TestMigrationIntegration(unittest.TestCase):
    """Integration tests for full migration workflow."""

    def test_full_migration_dry_run(self) -> None:
        """Simulate full migration: import, compare, reconcile, no changes."""
        # Create legacy data
        legacy_char = _make_character(hp=35, max_hp=50)
        legacy_event = _make_event(verified=True)
        legacy_campaign = _make_campaign(
            characters=(legacy_char,),
            events=(legacy_event,),
        )

        # Import
        imp = LegacyImport(
            campaign=legacy_campaign,
            dashboard_data={"scene": "tavern"},
            import_timestamp="2026-01-01T00:00:00Z",
        )

        # Reconcile (no target = self-validation)
        result = reconcile_campaign(imp)
        self.assertEqual(result.status, ReconciliationStatus.READY)
        self.assertTrue(result.can_cutover)

        # Verify no live changes (checkpoint is just a dict)
        self.assertIsInstance(result.proposed_checkpoint, dict)
        self.assertNotIn("live_data", result.proposed_checkpoint)

    def test_migration_with_rollback_scenario(self) -> None:
        """Simulate migration that should be blocked due to conflicts."""
        source_char = _make_character(hp=40)
        target_char = _make_character(hp=25)  # Different HP

        source = _make_campaign(characters=(source_char,))
        target = _make_campaign(characters=(target_char,))

        imp = LegacyImport(campaign=source)
        result = reconcile_campaign(imp, target)

        self.assertTrue(result.cutover_blocked)
        self.assertIn("conflicts", result.cutover_reasons[0])

    def test_migration_preserves_provenance(self) -> None:
        """Verify source provenance is preserved in checkpoint."""
        camp = _make_campaign()
        camp = LegacyCampaign(
            campaign_id=camp.campaign_id,
            name=camp.name,
            gm_name=camp.gm_name,
            characters=camp.characters,
            events=camp.events,
            current_scene=camp.current_scene,
            pending_decisions=camp.pending_decisions,
            hidden_clocks=camp.hidden_clocks,
            source=ImportSource.PATHBUILDER,
            imported_at="2026-01-01T00:00:00Z",
            source_gaps=camp.source_gaps,
        )

        imp = LegacyImport(campaign=camp)
        result = reconcile_campaign(imp)
        self.assertEqual(result.proposed_checkpoint["source"], "pathbuilder")


if __name__ == "__main__":
    unittest.main()