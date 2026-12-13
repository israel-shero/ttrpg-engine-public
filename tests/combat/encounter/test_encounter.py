import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.combat.encounter import (
    ActionKind,
    ActionRule,
    Operation,
    Participant,
    prepare_transition,
    replay_encounter,
    start_encounter,
)
from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import Command, ContractError, Role
from ttrpg_engine.events import EventLog
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository, Transaction

CAMPAIGN = "synthetic-campaign"
ENCOUNTER = "synthetic-encounter"
GM = ActorAccess(CAMPAIGN, "synthetic-gm", Role.TRUSTED_GM)
ROSTER = (
    Participant("scout", 2),
    Participant("guard", 1, enemy=True),
    Participant("lurker", 0, skill="stealth", enemy=True, hidden=True),
)
RULES = {
    "stride": ActionRule("stride", ActionKind.ACTION, 1),
    "activity": ActionRule("activity", ActionKind.ACTION, 2),
    "release": ActionRule("release", ActionKind.FREE),
    "react": ActionRule("react", ActionKind.REACTION, trigger="movement"),
    "notice": ActionRule("notice", ActionKind.FREE, trigger="movement"),
}


class TestEncounter(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "encounters.sqlite"
        self.repo = SQLiteRepository(self.path)
        with self.repo.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        self.log = EventLog()
        self.request = 0
        self.allow_actions = True

    def command(self, operation, actor=GM.principal_id, **params):
        self.request += 1
        key = str(self.request)
        return Command.from_mapping({
            "schema_version": 1,
            "campaign_id": CAMPAIGN,
            "request_id": "request-" + key,
            "intent_id": "intent-" + key,
            "action_id": "action-" + key,
            "expected_revision": len(self.log.events()),
            "action": operation.value,
            "actor_id": actor,
            "target_id": None,
            "rules_version": PF2E_REMASTER_RULES_VERSION,
            "visibility": "secret",
            "parameters": {"encounter_id": ENCOUNTER} | params,
        })

    def start(self):
        command = self.command(Operation.START)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=[15, 3, 8]):
            result = start_encounter(self.repo, command, GM, ROSTER)
        with self.repo.transaction() as tx:
            self.log.append(tx.events(CAMPAIGN)[0])
        return result

    def resolver(self, state, actor_id, action):
        if self.allow_actions and actor_id != "lurker":
            return RULES.get(action)
        return None

    def apply(self, operation, actor, **parameters):
        command = self.command(operation, actor, **parameters)
        transition = prepare_transition(
            command, GM, tuple(self.log.events()), resolve_action=self.resolver,
        )
        self.log.append(transition.event)
        return transition

    def act(self, actor, action="stride", event_id=None):
        return self.apply(Operation.ACT, actor, action=action, trigger_event_id=event_id)

    def trigger(self, source):
        return self.apply(Operation.TRIGGER, source.actor_id, trigger="movement",
                          source_event_id=source.event_id).event

    def test_atomic_initiative_retry_receipt_and_enemy_ties(self):
        command = self.command(Operation.START)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=[8, 9, 10]) as draw:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    executor.submit(start_encounter, self.repo, command, GM, ROSTER)
                    for _ in range(2)
                ]
                first, second = (future.result() for future in futures)
            self.assertEqual(draw.call_count, 3)
        self.assertEqual(first, second)
        reopened = SQLiteRepository(self.path)
        with reopened.transaction() as tx:
            events = tx.events(CAMPAIGN)
            receipt = tx.receipt(CAMPAIGN, first["receipt_id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].receipt_id, first["receipt_id"])
        self.assertEqual(receipt["initiative"]["guard"]["total"], 11)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow") as draw:
            state = replay_encounter(events, CAMPAIGN, ENCOUNTER)
            self.assertEqual(state.player_roster(), ("guard", "scout"))
            self.assertEqual(
                tuple(c.participant.actor_id for c in state.combatants),
                ("guard", "lurker", "scout"),
            )
            draw.assert_not_called()

    def test_invalid_start_and_duplicate_id_never_draw(self):
        command = self.command(Operation.START)
        player = ActorAccess(CAMPAIGN, "synthetic-player", Role.PLAYER)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow") as draw:
            for access, participants in ((player, ROSTER), (GM, (ROSTER[0], ROSTER[0]))):
                with self.assertRaises(ContractError):
                    start_encounter(self.repo, command, access, participants)
            draw.assert_not_called()
        self.start()
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow") as draw:
            with self.assertRaises(ContractError):
                start_encounter(self.repo, self.command(Operation.START), GM, ROSTER)
            draw.assert_not_called()

    def test_turn_budget_round_rollover_and_mid_turn_replay(self):
        self.start()
        with self.assertRaises(ContractError):
            self.apply(Operation.BEGIN_TURN, "guard")
        self.apply(Operation.BEGIN_TURN, "scout")
        with self.assertRaises(ContractError):
            self.act("guard")
        self.act("scout", "activity")
        spent = self.act("scout").state
        self.assertEqual(spent.combatant("scout").actions, 0)
        with self.assertRaises(ContractError):
            self.act("scout")
        self.act("scout", "release")
        self.apply(Operation.END_TURN, "scout")
        for actor in ("lurker", "guard"):
            self.apply(Operation.BEGIN_TURN, actor)
            self.apply(Operation.END_TURN, actor)
        self.assertEqual(self.apply(Operation.BEGIN_TURN, "scout").state.round_number, 2)
        expected = self.act("scout").state
        replayed = replay_encounter(self.log.events(), CAMPAIGN, ENCOUNTER)
        self.assertEqual(replayed, expected)
        self.assertEqual(replayed.combatant("scout").actions, 2)
        self.assertEqual(replayed.current_actor, "scout")
        self.assertEqual(replayed.player_roster(), ("scout", "guard"))
        self.assertTrue(self.apply(Operation.END, GM.principal_id).state.ended)
        with self.assertRaises(ContractError):
            self.act("scout")

    def test_reactions_and_triggered_free_actions_compete_per_occurrence(self):
        self.start()
        initial = self.apply(Operation.BEGIN_TURN, "scout").event
        occurrence = self.trigger(initial)
        with self.assertRaises(ContractError):
            self.act("guard", "react", occurrence.event_id)
        with self.assertRaises(ContractError):
            self.trigger(initial)
        self.act("scout", "notice", occurrence.event_id)
        with self.assertRaises(ContractError):
            self.act("scout", "react", occurrence.event_id)
        self.apply(Operation.END_TURN, "scout")
        self.apply(Operation.BEGIN_TURN, "lurker")
        self.apply(Operation.END_TURN, "lurker")
        occurrence = self.trigger(self.apply(Operation.BEGIN_TURN, "guard").event)
        self.act("scout", "react", occurrence.event_id)
        occurrence = self.trigger(self.act("guard").event)
        with self.assertRaises(ContractError):
            self.act("scout", "react", occurrence.event_id)
        self.act("scout", "notice", occurrence.event_id)

    def test_ready_expires_and_checks_live_requirements(self):
        self.start()
        self.apply(Operation.BEGIN_TURN, "scout")
        with self.assertRaises(ContractError):
            self.apply(Operation.READY, "scout", action="notice", trigger="movement")
        ready = self.apply(Operation.READY, "scout", action="release", trigger="movement")
        self.assertIsNone(ready.state.current_actor)
        self.assertEqual(ready.state.combatant("scout").actions, 0)
        event = self.trigger(self.apply(Operation.BEGIN_TURN, "lurker").event)
        parameters = {"action": "release", "trigger_event_id": event.event_id}
        self.allow_actions = False
        with self.assertRaises(ContractError):
            self.apply(Operation.USE_READY, "scout", **parameters)
        self.allow_actions = True
        used = self.apply(Operation.USE_READY, "scout", **parameters).state.combatant("scout")
        self.assertFalse(used.reaction)
        self.assertIsNone(used.readied)
        with self.assertRaises(ContractError):
            self.apply(Operation.USE_READY, "scout", **parameters)

    def test_delay_reentry_changes_order_and_preserves_remaining_turn(self):
        self.start()
        self.apply(Operation.BEGIN_TURN, "scout")
        self.apply(Operation.DELAY, "scout")
        self.apply(Operation.BEGIN_TURN, "lurker")
        occurrence = self.trigger(self.apply(Operation.END_TURN, "lurker").event)
        with self.assertRaises(ContractError):
            self.act("scout", "react", occurrence.event_id)
        resumed = self.apply(Operation.RETURN, "scout").state
        self.assertEqual(resumed.current_actor, "scout")
        self.assertEqual(resumed.combatant("scout").actions, 3)
        self.assertEqual(resumed.combatants[0].participant.actor_id, "lurker")
        with self.assertRaises(ContractError):
            self.apply(Operation.DELAY, "scout")
        self.apply(Operation.END_TURN, "scout")
        self.apply(Operation.BEGIN_TURN, "guard")
        self.act("guard", "release")
        with self.assertRaises(ContractError):
            self.apply(Operation.DELAY, "guard")
        self.apply(Operation.END_TURN, "guard")
        self.assertEqual(self.apply(Operation.BEGIN_TURN, "lurker").state.round_number, 2)

    def test_unclaimed_ready_and_delay_expire_at_next_slot(self):
        self.start()
        self.apply(Operation.BEGIN_TURN, "scout")
        self.apply(Operation.READY, "scout", action="stride", trigger="movement")
        self.apply(Operation.BEGIN_TURN, "lurker")
        self.apply(Operation.DELAY, "lurker")
        self.apply(Operation.BEGIN_TURN, "guard")
        self.apply(Operation.END_TURN, "guard")
        self.apply(Operation.BEGIN_TURN, "scout")
        self.apply(Operation.END_TURN, "scout")
        new_turn = self.apply(Operation.BEGIN_TURN, "lurker").state
        self.assertIsNone(new_turn.combatant("scout").readied)
        self.assertIsNone(new_turn.combatant("lurker").delayed_round)
        self.assertEqual(new_turn.combatant("lurker").actions, 3)
        self.assertEqual(new_turn.round_number, 2)
        self.assertEqual(new_turn.combatants[1].participant.actor_id, "lurker")

    def test_wrong_scope_and_unavailable_actor_actions_are_rejected(self):
        self.start()
        next_turn = self.command(Operation.BEGIN_TURN, "scout")
        history = tuple(self.log.events())
        with self.assertRaises(ContractError):
            prepare_transition(next_turn, ActorAccess("other", GM.principal_id, GM.role), history)
        self.apply(Operation.BEGIN_TURN, "scout")
        with self.assertRaises(ContractError):
            prepare_transition(next_turn, GM, tuple(self.log.events()))
        self.apply(Operation.END_TURN, "scout")
        self.apply(Operation.BEGIN_TURN, "lurker")
        with self.assertRaises(ContractError):
            self.act("lurker")

    def test_outcome_commit_fault_rolls_back_initiative_and_allows_same_request(self):
        command = self.command(Operation.START)
        commit = Transaction.commit_outcome

        def fail_after_savepoint(tx, *args):
            commit(tx, *args)
            raise RuntimeError("synthetic outcome fault")

        with (
            patch.object(Transaction, "commit_outcome", fail_after_savepoint),
            patch("ttrpg_engine.randomness.dice.secrets.randbelow", return_value=1),
            self.assertRaisesRegex(RuntimeError, "synthetic outcome fault"),
        ):
            start_encounter(self.repo, command, GM, ROSTER)
        with self.repo.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
            self.assertEqual(tx.events(CAMPAIGN), ())
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", return_value=10) as draw:
            result = start_encounter(self.repo, command, GM, ROSTER)
            self.assertEqual(draw.call_count, 3)
        with self.repo.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
            self.assertEqual(tx.receipt(CAMPAIGN, result["receipt_id"])["initiative"]["scout"]["total"], 13)
