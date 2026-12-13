import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.combat.actions import (
    Battlefield,
    DamageComponent,
    DamageTrigger,
    Defense,
    Fighter,
    Weapon,
    load_combat,
    prepare_economy,
    prepare_movement,
    strike,
)
from ttrpg_engine.combat.encounter import Operation, Participant, start_encounter
from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import Command, ContractError, Role
from ttrpg_engine.inventory import Durability
from ttrpg_engine.maps import Cell, GridMap, Terrain
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository, Transaction

CAMPAIGN = "synthetic-combat"
ENCOUNTER = "practice"
GM = ActorAccess(CAMPAIGN, "narrator", Role.TRUSTED_GM)
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"
STRIKE = "combat.strike"


class TestCombatActions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "combat.sqlite"
        self.repo = SQLiteRepository(self.path)
        self.request = 0
        with self.repo.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        weapons = {
            "plain": Weapon(8, (DamageComponent("slashing", "1d8"),), reach=10),
            "agile": Weapon(8, (
                DamageComponent("slashing", "1d8"),
                DamageComponent("fire", "1d4", condition="marked"),
                DamageComponent("cold", "1d4", condition="frozen"),
                DamageComponent("force", "1d6", DamageTrigger.CRITICAL),
            ), reach=10, agile=True, critical_effect="sword-off-guard"),
        }
        self.battlefield = Battlefield(
            GridMap(8, 5, {Cell(2, 1): Terrain.DIFFICULT, Cell(2, 0): Terrain.LOW_BARRIER},
                    {"scout": Cell(1, 0), "guard": Cell(3, 0)}),
            {
                "scout": Fighter(30, Defense(14), speed=20, weapons=weapons),
                "guard": Fighter(
                    80, Defense(13, immunities=frozenset({"force"}),
                                weaknesses={"fire": 3}, resistances={"slashing": 2}),
                    conditions=frozenset({"marked"}),
                    shield=Durability(3, 12, 6, 12), shield_raised=True, shield_block=True,
                ),
            },
        )
        command = self.command(Operation.START, actor=GM.principal_id)
        with patch(RANDOM, side_effect=[15, 2]):
            start_encounter(self.repo, command, GM, (
                Participant("scout", 0),
                Participant("guard", 0, enemy=True, reaction_before_first_turn=True),
            ))
        self.begin = prepare_economy(
            self.repo, self.command(Operation.BEGIN_TURN), GM, self.battlefield,
        )

    def command(self, operation, *, actor="scout", target=None, **parameters):
        self.request += 1
        with self.repo.transaction() as tx:
            revision = tx.campaign_revision(CAMPAIGN)
        return Command.from_mapping({
            "schema_version": 1,
            "campaign_id": CAMPAIGN,
            "request_id": f"request-{self.request}",
            "intent_id": f"intent-{self.request}",
            "action_id": f"action-{self.request}",
            "expected_revision": revision,
            "action": str(operation),
            "actor_id": actor,
            "target_id": target,
            "rules_version": PF2E_REMASTER_RULES_VERSION,
            "visibility": "secret",
            "parameters": {"encounter_id": ENCOUNTER} | parameters,
        })

    def strike_command(self, weapon="plain", target="guard"):
        return self.command(STRIKE, target=target, weapon_id=weapon, ready_trigger_id=None)

    def stored_receipt(self, result):
        with self.repo.transaction() as tx:
            return tx.receipt(CAMPAIGN, result["receipt_id"])

    def move(self, action, path, *, pending=None):
        cmd = self.command(action, path=path, ready_trigger_id=None)
        return prepare_movement(self.repo, cmd, GM, self.battlefield,
                                pending=(self.begin,) if pending is None else pending)

    def test_stride_step_staging_and_persisted_movement(self):
        with patch(RANDOM) as draw:
            step = self.move("combat.step", [[1, 0], [1, 1]])
            self.assertIsNone(step.event.receipt_id)
            self.assertFalse(step.provokes_movement_reactions)
            self.assertIsNone(step.state.encounter.trigger_source)
            self.assertEqual(step.state.encounter.combatant("scout").actions, 2)
            stride = self.move("combat.stride", [[1, 1], [2, 1], [3, 1]],
                               pending=(self.begin, step.event))
            self.assertTrue(stride.provokes_movement_reactions)
            self.assertEqual(stride.state.grid.positions["scout"], Cell(3, 1))
            with self.assertRaises(ContractError):
                self.move("combat.step", [[1, 0], [2, 1]])
            with self.assertRaises(ContractError):
                self.move("combat.stride", [[1, 0], [3, 1]])
            with self.assertRaises(ContractError):
                self.move("combat.stride", [[1, 0], [1, 1], [2, 1], [3, 1], [4, 1]])
            draw.assert_not_called()
        with patch(RANDOM, return_value=0):
            strike(self.repo, self.strike_command(), GM, self.battlefield,
                   pending=(self.begin, step.event, stride.event))
        state = load_combat(self.repo, CAMPAIGN, ENCOUNTER, self.battlefield)
        self.assertEqual(state.grid.positions["scout"], Cell(3, 1))
        self.assertEqual(state.encounter.combatant("scout").actions, 0)

    def test_cover_map_agile_miss_no_damage_and_action_exhaustion(self):
        with patch(RANDOM, return_value=0) as draw:
            first = strike(self.repo, self.strike_command(), GM, self.battlefield,
                           pending=(self.begin,))
            second = strike(self.repo, self.strike_command("agile"), GM, self.battlefield)
            third = strike(self.repo, self.strike_command(), GM, self.battlefield)
            with self.assertRaises(ContractError):
                strike(self.repo, self.strike_command(), GM, self.battlefield)
            self.assertEqual(draw.call_count, 3)
        receipts = [self.stored_receipt(result) for result in (first, second, third)]
        self.assertEqual([item["attack"]["dc"] for item in receipts], [15, 15, 15])
        self.assertEqual([item["attack"]["breakdown"]["base_modifier"] for item in receipts],
                         [8, 4, -2])
        self.assertTrue(all(item["damage"] == [] for item in receipts))

    def test_critical_condition_damage_shield_and_retry(self):
        command = self.strike_command("agile")
        with patch(RANDOM, side_effect=[19, 3, 1, 5]) as draw:
            outcome = strike(self.repo, command, GM, self.battlefield,
                             pending=(self.begin,), shield_block_actor="guard")
            retry = strike(self.repo, command, GM, self.battlefield,
                           pending=(self.begin,), shield_block_actor="guard")
            self.assertEqual(draw.call_count, 4)
            self.assertEqual(outcome, retry)
            duplicate = Command.from_mapping(command.to_mapping() | {"request_id": "alternate",
                                             "expected_revision": 2})
            with self.assertRaises(ContractError):
                strike(self.repo, duplicate, GM, self.battlefield, shield_block_actor="guard")
        receipt = self.stored_receipt(outcome)
        self.assertEqual(receipt["critical_effect"], "sword-off-guard")
        self.assertEqual([(row["damage_type"], row["amount"]) for row in receipt["damage"]],
                         [("slashing", 8), ("fire", 4), ("force", 6)])
        with patch(RANDOM) as draw:
            state = load_combat(SQLiteRepository(self.path), CAMPAIGN, ENCOUNTER, self.battlefield)
            draw.assert_not_called()
        guard = state.fighter("guard")
        self.assertEqual(guard.hp, 70)
        self.assertIn(("guard", "scout"), state.sword_off_guard)
        self.assertEqual(guard.shield.hp, 9)
        self.assertFalse(state.encounter.combatant("guard").reaction)

    def test_illegal_target_or_action_never_draws(self):
        with patch(RANDOM) as draw:
            for command, pending in (
                (self.strike_command(), ()),
                (self.strike_command(target="scout"), (self.begin,)),
                (self.strike_command(target="absent"), (self.begin,)),
                (self.strike_command("absent"), (self.begin,)),
            ):
                with self.assertRaises(ContractError):
                    strike(self.repo, command, GM, self.battlefield, pending=pending)
            draw.assert_not_called()

    def test_readied_strike_keeps_map_and_consumes_reaction(self):
        with patch(RANDOM, return_value=0):
            strike(self.repo, self.strike_command(), GM, self.battlefield, pending=(self.begin,))
        ready = prepare_economy(
            self.repo, self.command(Operation.READY, action=STRIKE, trigger="movement"),
            GM, self.battlefield,
        )
        begin_guard = prepare_economy(
            self.repo, self.command(Operation.BEGIN_TURN, actor="guard"),
            GM, self.battlefield, pending=(ready,),
        )
        move = prepare_movement(
            self.repo, self.command("combat.stride", actor="guard", path=[[3, 0], [3, 1]],
                                    ready_trigger_id=None),
            GM, self.battlefield, pending=(ready, begin_guard),
        ).event
        trigger = prepare_economy(
            self.repo, self.command(Operation.TRIGGER, actor="guard", trigger="movement",
                                    source_event_id=move.event_id),
            GM, self.battlefield, pending=(ready, begin_guard, move),
        )
        command = self.command(STRIKE, target="guard", weapon_id="agile",
                               ready_trigger_id=trigger.event_id)
        with patch(RANDOM, return_value=0) as draw:
            result = strike(self.repo, command, GM, self.battlefield,
                            pending=(ready, begin_guard, move, trigger))
            draw.assert_called_once()
        state = load_combat(self.repo, CAMPAIGN, ENCOUNTER, self.battlefield)
        self.assertFalse(state.encounter.combatant("scout").reaction)
        self.assertFalse(state.fighter("guard").shield_raised)
        self.assertEqual(self.stored_receipt(result)["attack"]["breakdown"]["base_modifier"], 4)

    def test_forged_receipt_cannot_apply_effect(self):
        commit = Transaction.commit_outcome

        def forge(tx, command, event, receipt, result):
            return commit(tx, command, replace(event, payload=dict(event.payload) | {
                "weapon_id": "forged",
            }), receipt, result)

        with patch.object(Transaction, "commit_outcome", forge), patch(RANDOM, return_value=19):
            strike(self.repo, self.strike_command(), GM, self.battlefield, pending=(self.begin,))
        with self.assertRaisesRegex(ContractError, "unbound Strike receipt"):
            load_combat(self.repo, CAMPAIGN, ENCOUNTER, self.battlefield)


if __name__ == "__main__":
    unittest.main()
