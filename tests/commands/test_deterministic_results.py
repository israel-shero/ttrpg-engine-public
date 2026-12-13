import unittest
from unittest.mock import Mock

from ttrpg_engine.commands import ActorAccess, PersistentCommandService
from ttrpg_engine.contracts import (
    Command,
    ContractError,
    ErrorCode,
    MechanicalKind,
    Role,
    classify_mechanical_action,
    classify_mechanical_event,
)


def command(action: str) -> Command:
    return Command.from_mapping({
        "schema_version": 1,
        "campaign_id": "synthetic",
        "request_id": "request-1",
        "intent_id": "intent-1",
        "action_id": "action-1",
        "expected_revision": 0,
        "action": action,
        "actor_id": "actor-1",
        "target_id": None,
        "rules_version": "v1",
        "visibility": "public",
        "parameters": {},
    })


class DeterministicClassificationTests(unittest.TestCase):
    def test_trusted_action_classification(self):
        self.assertEqual(classify_mechanical_action("inventory.apply"),
                         MechanicalKind.DETERMINISTIC)
        self.assertEqual(classify_mechanical_action("pf2e.check"),
                         MechanicalKind.RANDOM)
        self.assertEqual(classify_mechanical_action("set_hp"),
                         MechanicalKind.UNKNOWN)

    def test_movement_and_legacy_pairings(self):
        for action, kind, payload in (
            ("clock.advance", "clock.advanced", {}),
            ("clock.advance", "clock.occurrence_due", {}),
            ("inventory.apply", "inventory.updated", {}),
            ("continuity.record", "continuity.record", {}),
            ("combat.turn_sequence", "combat.turn_sequence", {}),
            ("combat.stride", "encounter.act", {"action": "combat.stride"}),
            ("combat.step", "encounter.use_ready", {"action": "combat.step"}),
            ("encounter.end_turn", "encounter.end_turn", {}),
        ):
            with self.subTest(action=action):
                self.assertIs(classify_mechanical_event(action, kind, payload),
                              MechanicalKind.DETERMINISTIC)
        for action in ("pf2e.cast-spell", "encounter.start", "combat.strike"):
            self.assertIs(classify_mechanical_event(action, action, {}), MechanicalKind.RANDOM)

    def test_unknown_or_disguised_action_rejected_before_registered_handler(self):
        for action, params in (("set_hp", {}), ("encounter.act", {"action": "combat.strike"})):
            handler = Mock()
            service = PersistentCommandService({action: handler})
            request = Command.from_mapping(command(action).to_mapping() | {"parameters": params})
            with self.assertRaises(ContractError) as failure:
                service.execute(request, access=ActorAccess("synthetic", "actor-1", Role.PLAYER))
            self.assertEqual(failure.exception.code, ErrorCode.INVALID_COMMAND)
            handler.assert_not_called()
