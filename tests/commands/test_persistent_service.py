import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.commands import (
    ActionSlot,
    ActorAccess,
    CommandService,
    PersistentCommandService,
    check_handler,
    clock_handler,
    encounter_start_handler,
    inventory_handler,
    strike_handler,
)
from ttrpg_engine.commands.clock import CLOCK_ADVANCE, CLOCK_RULES_VERSION
from ttrpg_engine.commands.inventory import (
    INVENTORY_APPLY,
    INVENTORY_RULES_VERSION,
    replay_inventory,
)
from ttrpg_engine.combat.actions import Battlefield, DamageComponent, Defense, Fighter, Weapon, load_combat
from ttrpg_engine.combat.encounter import Operation, Participant
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.inventory import Account, Durability, Inventory, Item
from ttrpg_engine.maps import Cell, GridMap
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository
from ttrpg_engine.time import replay_clock

CAMPAIGN = "synthetic"
GM = ActorAccess(CAMPAIGN, "gm", Role.TRUSTED_GM)
PLAYER = ActorAccess(CAMPAIGN, "owner", Role.PLAYER)
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"
ENCOUNTER = "practice"


def command(action, *, request, revision, actor="gm", target=None, rules=PF2E_REMASTER_RULES_VERSION,
            visibility=Visibility.SECRET, **parameters):
    return Command.from_mapping({
        "schema_version": 1, "campaign_id": CAMPAIGN, "request_id": f"request-{request}",
        "intent_id": f"intent-{request}", "action_id": f"action-{request}",
        "expected_revision": revision, "action": action, "actor_id": actor,
        "target_id": target, "rules_version": rules, "visibility": visibility.value,
        "parameters": parameters,
    })


class PersistentServiceTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "campaign.sqlite"
        self.repository = SQLiteRepository(self.path)
        with self.repository.transaction() as tx:
            tx.create_campaign(CAMPAIGN)

    def service(self, **handlers):
        return PersistentCommandService(handlers)

    def test_unknown_action_is_rejected_before_any_draw(self):
        service = self.service()
        with patch(RANDOM) as draw:
            with self.assertRaises(ContractError) as error:
                service.execute(command("set_hp", request=1, revision=0), access=GM)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_COMMAND)
            draw.assert_not_called()
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
            self.assertEqual(tx.events(CAMPAIGN), ())

    def test_duplicate_registration_is_rejected(self):
        service = self.service()
        handler = clock_handler(self.repository)
        service.register(CLOCK_ADVANCE, handler)
        with self.assertRaises(ContractError):
            service.register(CLOCK_ADVANCE, handler)
        self.assertEqual(service.actions, (CLOCK_ADVANCE,))

    def test_clock_advances_atomically_with_restart_replay_and_retry(self):
        service = self.service(**{CLOCK_ADVANCE: clock_handler(self.repository)})
        request = command(CLOCK_ADVANCE, request=1, revision=0, rules=CLOCK_RULES_VERSION,
                          target_tick=10)
        with patch(RANDOM) as draw:
            first = service.execute(request, access=GM)
            draw.assert_not_called()
        self.assertEqual(first["status"], "committed")
        self.assertEqual(first["in_world_time"], 10)
        self.assertEqual(first["revision"], 1)
        reopened = SQLiteRepository(self.path)
        with reopened.transaction() as tx:
            events = tx.events(CAMPAIGN)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
            self.assertEqual(tx.completed_command(CAMPAIGN, request.request_id)["result"], first)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_id, first["event_id"])
        self.assertEqual(events[0].sequence, 1)
        self.assertEqual(events[0].event_type, "clock.advanced")
        self.assertIsNone(events[0].receipt_id)
        self.assertEqual(events[0].in_world_time, 10)
        self.assertEqual(replay_clock(CAMPAIGN, events).tick, 10)
        retry_service = self.service(**{CLOCK_ADVANCE: clock_handler(reopened)})
        with patch(RANDOM) as draw:
            retry = retry_service.execute(request, access=GM)
            draw.assert_not_called()
        self.assertEqual(retry, first)
        with reopened.transaction() as tx:
            self.assertEqual(tx.events(CAMPAIGN), events)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)

    def test_clock_illegal_or_stale_commands_consume_nothing(self):
        service = self.service(**{CLOCK_ADVANCE: clock_handler(self.repository)})
        with patch(RANDOM) as draw:
            for cmd, code in (
                (command(CLOCK_ADVANCE, request=1, revision=0, rules=CLOCK_RULES_VERSION,
                         target_tick=10, actor="owner"), ErrorCode.FORBIDDEN),
                (command(CLOCK_ADVANCE, request=2, revision=0, target_tick=10),
                 ErrorCode.INVALID_COMMAND),
                (command(CLOCK_ADVANCE, request=3, revision=0, rules=CLOCK_RULES_VERSION,
                         target_tick=-1), ErrorCode.INVALID_COMMAND),
                (command(CLOCK_ADVANCE, request=4, revision=5, rules=CLOCK_RULES_VERSION,
                         target_tick=10), ErrorCode.STALE_REVISION),
            ):
                with self.subTest(cmd=cmd.action), self.assertRaises(ContractError) as error:
                    service.execute(cmd, access=GM if cmd.actor_id == "gm" else PLAYER)
                self.assertEqual(error.exception.code, code)
            draw.assert_not_called()
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)

    def test_inventory_commits_replays_and_retries(self):
        initial = Inventory((Account("porter", 50, strength=0),),
                            (Item("shield", "porter", "shield",
                                  durability=Durability(5, 20, 10, 20)),))

        def loader(cmd, history):
            return replay_inventory(history, CAMPAIGN) or initial

        service = self.service(**{INVENTORY_APPLY: inventory_handler(self.repository, loader)})
        result = service.execute(
            command(INVENTORY_APPLY, request=1, revision=0, rules=INVENTORY_RULES_VERSION,
                    operation="damage", item_id="shield", amount=8), access=GM,
        )
        self.assertEqual(result["status"], "committed")
        reopened = SQLiteRepository(self.path)
        with reopened.transaction() as tx:
            events = tx.events(CAMPAIGN)
        state = replay_inventory(events, CAMPAIGN)
        self.assertEqual(state.item("shield").durability.hp, 17)
        retry_service = self.service(
            **{INVENTORY_APPLY: inventory_handler(reopened, loader)})
        with patch(RANDOM) as draw:
            retry = retry_service.execute(
                command(INVENTORY_APPLY, request=1, revision=0, rules=INVENTORY_RULES_VERSION,
                        operation="damage", item_id="shield", amount=8), access=GM,
            )
            draw.assert_not_called()
        self.assertEqual(retry, result)

    def test_inventory_illegal_operation_consumes_nothing(self):
        initial = Inventory((Account("porter", 50, strength=0),),
                            (Item("shield", "porter", "shield",
                                  durability=Durability(5, 20, 10, 20)),))
        service = self.service(**{
            INVENTORY_APPLY: inventory_handler(
                self.repository, lambda cmd, history: replay_inventory(history, CAMPAIGN) or initial),
        })
        with patch(RANDOM) as draw:
            for index, (params, code) in enumerate((
                ({"operation": "teleport"}, ErrorCode.INVALID_COMMAND),
                ({"operation": "damage", "item_id": "absent", "amount": 1},
                 ErrorCode.ACTION_CONFLICT),
                ({"operation": "damage", "item_id": "shield", "amount": "x"},
                 ErrorCode.INVALID_COMMAND),
            )):
                with self.subTest(params=params), self.assertRaises(ContractError) as error:
                    service.execute(
                        command(INVENTORY_APPLY, request=index, revision=0,
                                rules=INVENTORY_RULES_VERSION, **params), access=GM,
                    )
                self.assertEqual(error.exception.code, code)
            draw.assert_not_called()
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
            self.assertEqual(tx.events(CAMPAIGN), ())

    def test_independent_identical_actions_both_commit(self):
        initial = Inventory((Account("porter", 50, strength=0),),
                            (Item("shield", "porter", "shield",
                                  durability=Durability(5, 20, 10, 20)),))

        def loader(cmd, history):
            return replay_inventory(history, CAMPAIGN) or initial

        service = self.service(**{INVENTORY_APPLY: inventory_handler(self.repository, loader)})
        first_request = command(INVENTORY_APPLY, request=1, revision=0, rules=INVENTORY_RULES_VERSION,
                                operation="damage", item_id="shield", amount=8)
        second_request = command(INVENTORY_APPLY, request=2, revision=1, rules=INVENTORY_RULES_VERSION,
                                 operation="damage", item_id="shield", amount=8)
        with patch(RANDOM) as draw:
            first = service.execute(first_request, access=GM)
            second = service.execute(second_request, access=GM)
            draw.assert_not_called()
        self.assertNotEqual(first["event_id"], second["event_id"])
        reopened = SQLiteRepository(self.path)
        with reopened.transaction() as tx:
            events = tx.events(CAMPAIGN)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 2)
            self.assertEqual(tx._db.execute(
                "SELECT COUNT(*) FROM roll_receipts WHERE campaign = ?", (CAMPAIGN,),
            ).fetchone(), (0,))
            for request, result in ((first_request, first), (second_request, second)):
                self.assertEqual(tx.completed_command(CAMPAIGN, request.request_id)["result"], result)
        self.assertEqual(len(events), 2)
        for revision, event, result in zip((1, 2), events, (first, second), strict=True):
            self.assertEqual(event.sequence, revision)
            self.assertEqual(event.event_type, "inventory.updated")
            self.assertIsNone(event.receipt_id)
            self.assertEqual(result, {"status": "committed", "event_id": event.event_id, "revision": revision})
        self.assertEqual(replay_inventory(events[:1], CAMPAIGN).item("shield").durability.hp, 17)
        self.assertEqual(replay_inventory(events, CAMPAIGN).item("shield").durability.hp, 14)

    def test_encounter_start_and_strike_share_the_service(self):
        battlefield = Battlefield(
            GridMap(8, 5, {}, {"scout": Cell(1, 0), "guard": Cell(3, 0)}),
            {
                "scout": Fighter(30, Defense(14), speed=20,
                                 weapons={"plain": Weapon(8, (DamageComponent("slashing", "1d8"),), reach=10)}),
                "guard": Fighter(80, Defense(13), speed=20),
            },
        )
        staged: list = []

        def pending(cmd):
            return tuple(staged)

        service = self.service(**{
            Operation.START.value: encounter_start_handler(self.repository, (
                Participant("scout", 0), Participant("guard", 0, enemy=True),
            )),
            "combat.strike": strike_handler(self.repository, battlefield, pending),
        })
        with patch(RANDOM, side_effect=[15, 2, 0]):
            started = service.execute(
                command(Operation.START.value, request=1, revision=0,
                        encounter_id=ENCOUNTER), access=GM,
            )
            self.assertEqual(started["status"], "committed")
            from ttrpg_engine.combat.actions import prepare_economy
            begin = prepare_economy(
                self.repository,
                command(Operation.BEGIN_TURN.value, request=2, revision=1, actor="scout",
                        encounter_id=ENCOUNTER), GM, battlefield,
            )
            staged.append(begin)
            strike = service.execute(
                command("combat.strike", request=3, revision=1, actor="scout", target="guard",
                        encounter_id=ENCOUNTER, weapon_id="plain", ready_trigger_id=None),
                access=GM,
            )
        self.assertEqual(strike["status"], "committed")
        state = load_combat(SQLiteRepository(self.path), CAMPAIGN, ENCOUNTER, battlefield)
        self.assertEqual(state.encounter.combatant("scout").actions, 2)

    def test_inventory_place_repair_and_transfer_commit(self):
        initial = Inventory(
            (Account("porter", 50, strength=0), Account("shop", 200)),
            (
                Item("shield", "porter", "shield", durability=Durability(5, 20, 10, 12),
                     wearable=True),
                Item("supply", "shop", "marker", quantity=6, bulk_tenths=1),
            ),
        )

        def loader(cmd, history):
            return replay_inventory(history, CAMPAIGN) or initial

        service = self.service(**{INVENTORY_APPLY: inventory_handler(self.repository, loader)})
        service.execute(
            command(INVENTORY_APPLY, request=1, revision=0, rules=INVENTORY_RULES_VERSION,
                    operation="repair", owner_id="porter", item_id="shield", amount=5,
                    price_copper=10, payee="shop"), access=GM,
        )
        service.execute(
            command(INVENTORY_APPLY, request=2, revision=1, rules=INVENTORY_RULES_VERSION,
                    operation="place", owner_id="porter", item_id="shield",
                    placement="worn"), access=GM,
        )
        service.execute(
            command(INVENTORY_APPLY, request=3, revision=2, rules=INVENTORY_RULES_VERSION,
                    operation="transfer", trade_id="sale", owner_id="shop", recipient="porter",
                    item={"item_id": "supply", "quantity": 2, "split_id": "sold"}), access=GM,
        )
        with self.repository.transaction() as tx:
            events = tx.events(CAMPAIGN)
        state = replay_inventory(events, CAMPAIGN)
        self.assertEqual(state.item("shield").durability.hp, 17)
        self.assertEqual(state.item("shield").placement.value, "worn")
        self.assertEqual(state.account("porter").copper, 40)
        self.assertEqual(state.account("shop").copper, 210)
        self.assertEqual(state.item("sold").owner_id, "porter")
        self.assertEqual(state.item("supply").quantity, 4)

    def test_check_handler_uses_grant_and_rejects_without_one(self):
        commands = CommandService(self.repository)
        slot = ActionSlot(
            campaign_id=CAMPAIGN, actor_id="scout", owner_id="owner", target_id="target",
            action_id="action-1", intent_id="intent-1", expected_revision=0,
            visibility=Visibility.PUBLIC, dc=15, modifier=0, action_budget=1,
            cost=1, followup=None,
        )
        service = self.service(**{"pf2e.check": check_handler(commands, lambda cmd: slot)})
        with patch(RANDOM, return_value=17):
            result = service.execute(
                command("pf2e.check", request=1, revision=0, actor="scout", target="target",
                        rules=PF2E_REMASTER_RULES_VERSION, visibility=Visibility.PUBLIC),
                access=PLAYER,
            )
        self.assertEqual(result["status"], "committed")
        empty = self.service(**{"pf2e.check": check_handler(commands, lambda cmd: None)})
        with patch(RANDOM) as draw:
            with self.assertRaises(ContractError) as error:
                empty.execute(
                    command("pf2e.check", request=2, revision=0, actor="scout", target="target",
                            rules=PF2E_REMASTER_RULES_VERSION, visibility=Visibility.PUBLIC),
                    access=PLAYER,
                )
            self.assertEqual(error.exception.code, ErrorCode.FORBIDDEN)
            draw.assert_not_called()

    def test_service_api_reaches_the_persistent_service_end_to_end(self):
        import json

        from ttrpg_engine.api import API_VERSION, ServiceAPI
        from ttrpg_engine.security import CampaignAuthorization, Membership, Session

        class Directory:
            def __init__(self, sessions, memberships):
                self._sessions = sessions
                self._memberships = memberships

            def session(self, digest):
                return self._sessions.get(digest)

            def membership(self, campaign_id, principal_id):
                return self._memberships.get((campaign_id, principal_id))

        sessions: dict[bytes, Session] = {}
        directory = Directory(sessions, {
            (CAMPAIGN, "gm"): Membership(CAMPAIGN, "gm", Role.TRUSTED_GM),
        })
        auth = CampaignAuthorization(directory, token_key=b"k" * 32, clock=lambda: 1000.0)
        token, session = auth.issue("gm")
        sessions[session.digest] = session
        service = self.service(**{CLOCK_ADVANCE: clock_handler(self.repository)})
        api = ServiceAPI(auth=auth, command_service=service, repository=self.repository)
        headers = {"Authorization": f"Bearer {token}", "X-Forwarded-Proto": "https"}
        body = {
            "api_version": API_VERSION,
            "command": {
                "schema_version": 1, "campaign_id": CAMPAIGN, "request_id": "request-1",
                "intent_id": "intent-1", "action_id": "action-1", "expected_revision": 0,
                "action": CLOCK_ADVANCE, "actor_id": "gm", "target_id": None,
                "rules_version": CLOCK_RULES_VERSION, "visibility": "secret",
                "parameters": {"target_tick": 5},
            },
        }
        response = api.submit_command(headers, json.dumps(body))
        self.assertTrue(response.ok)
        self.assertEqual(response.data["result"]["in_world_time"], 5)
        with self.repository.transaction() as tx:
            events = tx.events(CAMPAIGN)
        self.assertEqual(replay_clock(CAMPAIGN, events).tick, 5)
        # A public projection must not leak the secret clock event.
        listed = api.list_events(headers, campaign_id=CAMPAIGN)
        self.assertTrue(listed.ok)
        self.assertEqual(listed.data["items"], [])


if __name__ == "__main__":
    unittest.main()
