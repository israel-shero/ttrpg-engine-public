import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService, Followup
from ttrpg_engine.contracts import Command, ContractError, Role, Visibility
from ttrpg_engine.projections import CampaignViews, ProjectionError, ViewAccess
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository

RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"


class SyntheticBoundaryTests(unittest.TestCase):
    def test_failed_secret_check_cannot_trigger_effect_or_disclose_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = SQLiteRepository(Path(directory) / "synthetic.sqlite")
            with repo.transaction() as tx:
                tx.create_campaign("test-campaign")
            service = CommandService(repo)
            access = ActorAccess("test-campaign", "fixture-gm", Role.TRUSTED_GM)
            slot = ActionSlot("test-campaign", "fixture-actor", "fixture-player", "fixture-target",
                              "action-1", "intent-1", 0, Visibility.SECRET, 20, 0, 1,
                              followup=Followup.DAMAGE)
            wire = {
                "schema_version": 1, "campaign_id": "test-campaign", "request_id": "request-1",
                "intent_id": "intent-1", "action_id": "action-1", "expected_revision": 0,
                "action": "pf2e.check", "actor_id": "fixture-actor", "target_id": "fixture-target",
                "rules_version": PF2E_REMASTER_RULES_VERSION, "visibility": "secret",
                "parameters": {},
            }
            player = ViewAccess("test-campaign", Role.PLAYER)
            before = CampaignViews(player, (), public_id_key=bytes(range(32)))
            with patch(RANDOM, return_value=3) as rng:
                with self.assertRaises(ContractError):
                    service.declare(Command.from_mapping(wire | {
                        "parameters": {"trigger": "success", "receipt_id": "fixture-claim"},
                    }), slot, access)
                rng.assert_not_called()
                result = service.resolve(service.declare(Command.from_mapping(wire), slot, access), access)
                rng.assert_called_once_with(20)
            with repo.transaction() as tx:
                receipt = tx.receipt("test-campaign", result["receipt_id"])
                events = tx.events("test-campaign")
            self.assertNotIn("followup", receipt)
            self.assertIsNone(events[0].payload["effect"])
            after = CampaignViews(player, events, public_id_key=bytes(range(32)))
            self.assertEqual(before.public_events(), after.public_events())
            self.assertEqual(before.public_state(), after.public_state())
            with self.assertRaisesRegex(ProjectionError, "^Campaign view unavailable$"):
                after.public_receipt(result["receipt_id"])
