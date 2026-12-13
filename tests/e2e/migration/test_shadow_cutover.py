"""End-to-end tests for shadow mode and cutover gate (MIG-02)."""

from __future__ import annotations

import json
import unittest

from ttrpg_engine.migration.shadow import (
    CutoverGate,
    CutoverRecord,
    CutoverStatus,
    ShadowComparison,
    ShadowReplay,
    ShadowResult,
)


def _make_result(
    action_id: str = "act-1",
    sequence: int = 0,
    match: bool = True,
    expected_degree: str = "success",
    actual_degree: str = "success",
    expected_damage: int = 10,
    actual_damage: int = 10,
) -> ShadowResult:
    return ShadowResult(
        action_id=action_id,
        sequence=sequence,
        expected_degree=expected_degree,
        actual_degree=actual_degree,
        match=match,
        expected_damage=expected_damage,
        actual_damage=actual_damage,
        notes="" if match else "degree mismatch",
    )


def _make_comparison(
    results: tuple[ShadowResult, ...] | None = None,
    approved: tuple[str, ...] = (),
) -> ShadowComparison:
    if results is None:
        results = (_make_result(),)
    matched = sum(1 for r in results if r.match)
    mismatched = len(results) - matched
    return ShadowComparison(
        campaign_id="camp-1",
        results=results,
        total_actions=len(results),
        matched_actions=matched,
        mismatched_actions=mismatched,
        approved_discrepancies=approved,
        all_approved=len(approved) >= mismatched,
    )


class TestShadowResult(unittest.TestCase):
    def test_result_creation(self) -> None:
        result = _make_result()
        self.assertEqual(result.action_id, "act-1")
        self.assertTrue(result.match)
        self.assertEqual(result.expected_degree, "success")

    def test_result_requires_action_id(self) -> None:
        with self.assertRaises(ValueError):
            ShadowResult(
                action_id="",
                sequence=0,
                expected_degree="success",
                actual_degree="success",
                match=True,
            )

    def test_result_mismatch_requires_notes(self) -> None:
        with self.assertRaises(ValueError):
            ShadowResult(
                action_id="act-1",
                sequence=0,
                expected_degree="success",
                actual_degree="failure",
                match=False,
                notes="",
            )

    def test_result_to_dict(self) -> None:
        result = _make_result()
        data = result.to_dict()
        self.assertEqual(data["action_id"], "act-1")
        self.assertTrue(data["match"])


class TestShadowComparison(unittest.TestCase):
    def test_comparison_all_match(self) -> None:
        comp = _make_comparison()
        self.assertEqual(comp.match_rate, 1.0)
        self.assertFalse(comp.has_unapproved_discrepancies)

    def test_comparison_with_mismatch(self) -> None:
        results = (
            _make_result(match=True),
            _make_result(action_id="act-2", sequence=1, match=False),
        )
        comp = _make_comparison(results)
        self.assertEqual(comp.match_rate, 0.5)
        self.assertTrue(comp.has_unapproved_discrepancies)

    def test_comparison_with_approved_discrepancy(self) -> None:
        results = (
            _make_result(match=True),
            _make_result(action_id="act-2", sequence=1, match=False),
        )
        comp = _make_comparison(results, approved=("act-2",))
        self.assertFalse(comp.has_unapproved_discrepancies)
        self.assertTrue(comp.all_approved)

    def test_comparison_validation(self) -> None:
        with self.assertRaises(ValueError):
            ShadowComparison(
                campaign_id="",
                results=(),
                total_actions=0,
                matched_actions=0,
                mismatched_actions=0,
            )

        with self.assertRaises(ValueError):
            ShadowComparison(
                campaign_id="camp-1",
                results=(_make_result(),),
                total_actions=2,  # Wrong count
                matched_actions=1,
                mismatched_actions=0,
            )

    def test_comparison_to_dict(self) -> None:
        comp = _make_comparison()
        data = comp.to_dict()
        self.assertEqual(data["campaign_id"], "camp-1")
        self.assertEqual(data["total_actions"], 1)
        self.assertEqual(data["match_rate"], 1.0)


class TestShadowReplay(unittest.TestCase):
    def test_replay_creation(self) -> None:
        replay = ShadowReplay(
            campaign_id="camp-1",
            started_at="2026-01-01T00:00:00Z",
            seed=42,
        )
        self.assertEqual(replay.campaign_id, "camp-1")
        self.assertEqual(replay.seed, 42)
        self.assertFalse(replay.is_complete)

    def test_replay_requires_campaign_id(self) -> None:
        with self.assertRaises(ValueError):
            ShadowReplay(
                campaign_id="",
                started_at="2026-01-01T00:00:00Z",
                seed=42,
            )

    def test_replay_negative_seed(self) -> None:
        with self.assertRaises(ValueError):
            ShadowReplay(
                campaign_id="camp-1",
                started_at="2026-01-01T00:00:00Z",
                seed=-1,
            )

    def test_replay_to_dict(self) -> None:
        replay = ShadowReplay(
            campaign_id="camp-1",
            started_at="2026-01-01T00:00:00Z",
            seed=42,
        )
        data = replay.to_dict()
        self.assertEqual(data["campaign_id"], "camp-1")
        self.assertFalse(data["is_complete"])


class TestCutoverRecord(unittest.TestCase):
    def test_record_creation(self) -> None:
        record = CutoverRecord(
            cutover_id="cut-1",
            campaign_id="camp-1",
            timestamp="2026-01-01T00:00:00Z",
            from_authority="legacy",
            to_authority="ttrpg-engine",
            checkpoint_id="chk-1",
            approved_by="owner",
            status=CutoverStatus.COMPLETED,
        )
        self.assertEqual(record.cutover_id, "cut-1")
        self.assertEqual(record.status, CutoverStatus.COMPLETED)

    def test_record_requires_fields(self) -> None:
        with self.assertRaises(ValueError):
            CutoverRecord(
                cutover_id="",
                campaign_id="camp-1",
                timestamp="2026-01-01T00:00:00Z",
                from_authority="legacy",
                to_authority="ttrpg-engine",
                checkpoint_id="chk-1",
                approved_by="owner",
                status=CutoverStatus.COMPLETED,
            )

        with self.assertRaises(ValueError):
            CutoverRecord(
                cutover_id="cut-1",
                campaign_id="camp-1",
                timestamp="2026-01-01T00:00:00Z",
                from_authority="legacy",
                to_authority="ttrpg-engine",
                checkpoint_id="chk-1",
                approved_by="",
                status=CutoverStatus.COMPLETED,
            )

    def test_record_to_json(self) -> None:
        record = CutoverRecord(
            cutover_id="cut-1",
            campaign_id="camp-1",
            timestamp="2026-01-01T00:00:00Z",
            from_authority="legacy",
            to_authority="ttrpg-engine",
            checkpoint_id="chk-1",
            approved_by="owner",
            status=CutoverStatus.COMPLETED,
        )
        data = json.loads(record.to_json())
        self.assertEqual(data["cutover_id"], "cut-1")
        self.assertEqual(data["status"], "completed")


class TestCutoverGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = CutoverGate()

    def test_evaluate_pending_no_approval(self) -> None:
        comp = _make_comparison()
        status = self.gate.evaluate(comp, owner_approved=False, approved_by="owner")
        self.assertEqual(status, CutoverStatus.REJECTED)

    def test_evaluate_approved_clean(self) -> None:
        comp = _make_comparison()
        status = self.gate.evaluate(comp, owner_approved=True, approved_by="owner")
        self.assertEqual(status, CutoverStatus.APPROVED)

    def test_evaluate_rejected_with_discrepancies(self) -> None:
        results = (_make_result(match=False),)
        comp = _make_comparison(results)
        status = self.gate.evaluate(comp, owner_approved=True, approved_by="owner")
        self.assertEqual(status, CutoverStatus.REJECTED)

    def test_evaluate_approved_with_approved_discrepancies(self) -> None:
        results = (_make_result(match=False),)
        comp = _make_comparison(results, approved=("act-1",))
        status = self.gate.evaluate(comp, owner_approved=True, approved_by="owner")
        self.assertEqual(status, CutoverStatus.APPROVED)

    def test_record_cutover(self) -> None:
        record = self.gate.record_cutover(
            campaign_id="camp-1",
            checkpoint_id="chk-1",
            approved_by="owner",
        )
        self.assertEqual(record.status, CutoverStatus.COMPLETED)
        self.assertEqual(record.to_authority, "ttrpg-engine")
        self.assertIsNotNone(self.gate.get_record(record.cutover_id))

    def test_record_rollback(self) -> None:
        record = self.gate.record_rollback(
            cutover_id="cut-1",
            reason="health check failed",
            restored_from="backup-1",
        )
        self.assertEqual(record.status, CutoverStatus.ROLLED_BACK)
        self.assertEqual(record.to_authority, "legacy")
        self.assertIn("health check", record.rollback_reason)

    def test_list_records(self) -> None:
        self.gate.record_cutover("camp-1", "chk-1", "owner")
        self.gate.record_cutover("camp-2", "chk-2", "owner")
        records = self.gate.list_records()
        self.assertEqual(len(records), 2)

    def test_verify_checkpoint(self) -> None:
        checkpoint = {
            "campaign_id": "camp-1",
            "name": "Test",
            "character_count": "2",
        }
        self.assertTrue(self.gate.verify_checkpoint(checkpoint))

        invalid = {"campaign_id": "camp-1"}
        self.assertFalse(self.gate.verify_checkpoint(invalid))

    def test_compute_checksum(self) -> None:
        data = {"campaign_id": "camp-1", "name": "Test"}
        checksum = self.gate.compute_checksum(data)
        self.assertEqual(len(checksum), 64)  # SHA-256 hex
        # Same data = same checksum
        self.assertEqual(checksum, self.gate.compute_checksum(data))


class TestShadowCutoverIntegration(unittest.TestCase):
    """End-to-end shadow and cutover workflow."""

    def test_full_shadow_cutover_workflow(self) -> None:
        """Complete workflow: shadow replay, compare, approve, cutover."""
        gate = CutoverGate()

        # Shadow replay with mixed results
        results = (
            _make_result(action_id="act-1", sequence=0, match=True),
            _make_result(action_id="act-2", sequence=1, match=True),
            _make_result(action_id="act-3", sequence=2, match=False),
        )
        comp = _make_comparison(results, approved=("act-3",))

        # Evaluate
        status = gate.evaluate(comp, owner_approved=True, approved_by="owner")
        self.assertEqual(status, CutoverStatus.APPROVED)

        # Record cutover
        record = gate.record_cutover(
            campaign_id="camp-1",
            checkpoint_id="chk-1",
            approved_by="owner",
        )
        self.assertEqual(record.status, CutoverStatus.COMPLETED)

        # Verify record
        retrieved = gate.get_record(record.cutover_id)
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved.campaign_id, "camp-1")

    def test_cutover_rejected_then_approved(self) -> None:
        """Cutover rejected initially, then approved after fixing discrepancies."""
        gate = CutoverGate()

        # Initial comparison with unapproved discrepancy
        results = (_make_result(match=False),)
        comp = _make_comparison(results)
        status = gate.evaluate(comp, owner_approved=True, approved_by="owner")
        self.assertEqual(status, CutoverStatus.REJECTED)

        # After approval of discrepancy
        comp_approved = _make_comparison(results, approved=("act-1",))
        status = gate.evaluate(comp_approved, owner_approved=True, approved_by="owner")
        self.assertEqual(status, CutoverStatus.APPROVED)

    def test_rollback_workflow(self) -> None:
        """Cutover then rollback."""
        gate = CutoverGate()

        # Cutover
        cutover = gate.record_cutover("camp-1", "chk-1", "owner")

        # Rollback
        rollback = gate.record_rollback(
            cutover_id=cutover.cutover_id,
            reason="data corruption detected",
            restored_from="backup-001",
        )

        self.assertEqual(rollback.status, CutoverStatus.ROLLED_BACK)
        self.assertEqual(rollback.to_authority, "legacy")

        # Both records exist
        records = gate.list_records()
        self.assertEqual(len(records), 2)

    def test_checkpoint_verification(self) -> None:
        """Verify checkpoint before cutover."""
        gate = CutoverGate()

        valid_checkpoint = {
            "campaign_id": "camp-1",
            "name": "Test Campaign",
            "gm_name": "GM",
            "character_count": "3",
            "event_count": "50",
            "source": "pathbuilder",
        }
        self.assertTrue(gate.verify_checkpoint(valid_checkpoint))

        checksum = gate.compute_checksum(valid_checkpoint)
        self.assertTrue(checksum)


if __name__ == "__main__":
    unittest.main()