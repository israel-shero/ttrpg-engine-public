import unittest
from dataclasses import replace

from ttrpg_engine.migration.importer import ImportSource, LegacyCampaign, LegacyCharacter, LegacyEvent, LegacyImport
from ttrpg_engine.migration.readiness import assess_shadow_readiness
from ttrpg_engine.migration.shadow import ShadowComparison, ShadowResult


class ShadowReadinessTests(unittest.TestCase):
    def setUp(self):
        actor = LegacyCharacter(
            "synthetic-actor", "Practice Scout", 2, "human", "fighter", "fixture",
            {"strength": 2}, 14, 22, 17, 25, resources={"focus": 1}, conditions=("frightened",),
            source=ImportSource.DASHBOARD,
        )
        event = LegacyEvent("archive-1", 1, "check", actor.character_id, "fixture-time",
                            {"outcome": "uncertain"}, is_fabricated=True)
        baseline = LegacyCampaign(
            "synthetic-campaign", "Fixture", "Synthetic operator", (actor,), (event,),
            current_scene="Practice room", hidden_clocks={"GM_ONLY_SENTINEL": 2},
        )
        build = replace(actor, source=ImportSource.PATHBUILDER, source_version="fixture-v5", hp=22)
        self.legacy = LegacyImport(baseline, pathbuilder_characters=(build,))
        self.digests = {source: "a" * 64 for source in (
            ImportSource.DASHBOARD, ImportSource.GM_LEDGER, ImportSource.TRANSCRIPT, ImportSource.PATHBUILDER,
        )}
        self.shadow = replace(baseline)
        self.restored = replace(self.shadow)
        self.replay = ShadowComparison(
            baseline.campaign_id, (ShadowResult("synthetic-check", 1, "success", "success", True),), 1, 1, 0,
        )

    def assess(self, **overrides):
        values = dict(source_digests=self.digests, shadow=self.shadow, replay=self.replay, restored=self.restored)
        return assess_shadow_readiness(self.legacy, **(values | overrides))

    def test_clean_shadow_is_ready_only_for_owner_review(self):
        result = self.assess()
        self.assertTrue(result.ready_for_owner_review)
        self.assertEqual((result.historical_unverified, result.historical_fabricated), (1, 1))
        self.assertNotIn("GM_ONLY_SENTINEL", repr(result))
        self.assertFalse(self.legacy.campaign.events[0].is_verified)

    def test_missing_sources_self_comparison_empty_replay_and_missing_restore_block(self):
        empty = ShadowComparison(self.legacy.campaign.campaign_id, (), 0, 0, 0)
        result = self.assess(source_digests={}, shadow=self.legacy.campaign, replay=empty, restored=None)
        self.assertEqual(result.blockers, (
            "source_provenance_incomplete", "independent_shadow_checkpoint_required",
            "shadow_replay_not_verified", "restore_not_verified",
        ))

    def test_changed_conditions_build_or_historical_certainty_blocks(self):
        actor, = self.shadow.characters
        event, = self.shadow.events
        changed = replace(self.shadow, characters=(replace(actor, conditions=()),),
                          events=(replace(event, is_verified=True),))
        self.assertIn("shadow_checkpoint_discrepancy", self.assess(shadow=changed).blockers)
        build, = self.legacy.pathbuilder_characters
        self.legacy = replace(self.legacy, pathbuilder_characters=(replace(build, max_hp=30),))
        self.assertIn("native_build_discrepancy", self.assess().blockers)

    def test_replay_flag_cannot_hide_mismatch_and_restore_must_preserve_restricted_state(self):
        wrong = replace(self.replay.results[0], actual_damage=3)
        replay = replace(self.replay, results=(wrong,))
        restored = replace(self.restored, hidden_clocks={})
        self.assertEqual(self.assess(replay=replay, restored=restored).blockers,
                         ("shadow_replay_not_verified", "restore_not_verified"))

    def test_duplicate_shadow_actor_and_replay_sequence_fail_closed(self):
        shadow = replace(self.shadow, characters=self.shadow.characters * 2)
        action, = self.replay.results
        replay = replace(self.replay, results=(action, replace(action, action_id="synthetic-second")),
                         total_actions=2, matched_actions=2)
        self.assertIn("shadow_checkpoint_discrepancy", self.assess(shadow=shadow).blockers)
        self.assertEqual(self.assess(replay=replay).blockers, ("shadow_replay_not_verified",))
