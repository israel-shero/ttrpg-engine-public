"""Practice campaign through the authenticated public and trusted GM entry points."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.storage.postgres import test_parity
from ttrpg_engine.api import API_VERSION, ServiceAPI
from ttrpg_engine.combat.actions import (
    Battlefield, DamageComponent, Defense, Fighter, Weapon, load_combat, prepare_economy,
)
from ttrpg_engine.combat.encounter import Operation, Participant
from ttrpg_engine.commands import (
    ActionSlot, ActorAccess, CommandService, PersistentCommandService,
    check_handler, clock_handler, encounter_start_handler, strike_handler,
)
from ttrpg_engine.commands.clock import CLOCK_ADVANCE, CLOCK_RULES_VERSION
from ttrpg_engine.commands.inventory import INVENTORY_APPLY, INVENTORY_RULES_VERSION, apply_inventory, replay_inventory
from ttrpg_engine.inventory import Account, Durability, Inventory, Item
from ttrpg_engine.contracts import Command, ContractError, Role, Visibility
from ttrpg_engine.continuity.updates import ACTION, VERSION, record_update
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.integrations.mcp import McpAdapter, McpError, McpSession
from ttrpg_engine.maps import Cell, GridMap
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.security import CampaignAuthorization, Membership
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository
from ttrpg_engine.time import replay_clock

CAMPAIGN = "practice-campaign"
ENCOUNTER = "practice-encounter"
RNG = "ttrpg_engine.randomness.dice.secrets.randbelow"


class Directory:
    def __init__(self):
        self.sessions = {}
        self.memberships = {
            "gm": Membership(CAMPAIGN, "gm", Role.TRUSTED_GM),
            "player": Membership(CAMPAIGN, "player", Role.PLAYER, frozenset({"scout"})),
        }

    def session(self, digest):
        return self.sessions.get(digest)

    def membership(self, campaign_id, principal_id):
        return self.memberships.get(principal_id) if campaign_id == CAMPAIGN else None


def wire(action, identity, revision, *, actor="gm", target=None,
         visibility="secret", rules=PF2E_REMASTER_RULES_VERSION, **parameters):
    return {
        "schema_version": 1, "campaign_id": CAMPAIGN,
        "request_id": f"request-{identity}", "intent_id": f"intent-{identity}",
        "action_id": f"action-{identity}", "expected_revision": revision,
        "action": action, "actor_id": actor, "target_id": target,
        "rules_version": rules, "visibility": visibility, "parameters": parameters,
    }


class PracticeCampaign:
    def setUp(self):
        self.repo = self.open_repository()
        with self.repo.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        directory = Directory()
        self.directory = directory
        self.auth = CampaignAuthorization(directory, token_key=b"a" * 32)
        self.headers = {}
        for principal in ("gm", "player"):
            token, session = self.auth.issue(principal)
            directory.sessions[session.digest] = session
            self.headers[principal] = {
                "Authorization": f"Bearer {token}", "X-Forwarded-Proto": "https",
            }
        self.session = McpSession(CAMPAIGN, self.headers["player"])
        self.battlefield = Battlefield(
            GridMap(8, 5, {}, {"scout": Cell(1, 0), "guard": Cell(3, 0)}),
            {
                "scout": Fighter(30, Defense(14), speed=20,
                                 weapons={"sword": Weapon(8, (DamageComponent("slashing", "1d8"),), reach=10)}),
                "guard": Fighter(30, Defense(13), speed=20),
            },
        )
        self.pending = ()
        self.grants = {
            f"action-{identity}": ActionSlot(
                CAMPAIGN, "scout", "player", "tracks", f"action-{identity}", f"intent-{identity}",
                revision, Visibility.PUBLIC, dc=15, modifier=5, action_budget=2,
            )
            for identity, revision in (("track", 0), ("track-again", 1))
        }
        self.bind(self.repo)

    def bind(self, repo):
        service = PersistentCommandService({
            "pf2e.check": check_handler(CommandService(repo), lambda cmd: self.grants.get(cmd.action_id)),
            Operation.START.value: encounter_start_handler(repo, (
                Participant("scout", 0), Participant("guard", 0, enemy=True),
            )),
            "combat.strike": strike_handler(repo, self.battlefield, lambda _: self.pending),
            CLOCK_ADVANCE: clock_handler(repo),
        })
        self.api = ServiceAPI(auth=self.auth, command_service=service, repository=repo)
        self.mcp = McpAdapter(self.api)

    def player_check(self, command):
        return self.mcp.call_tool(self.session, "submit_command", {"command": command})

    def gm_command(self, command):
        response = self.api.submit_command(self.headers["gm"], json.dumps({
            "api_version": API_VERSION, "command": command,
        }))
        self.assertTrue(response.ok, response.error)
        return response.data["result"]

    def test_explore_encounter_recover_and_resume(self):
        first = wire("pf2e.check", "track", 0, actor="scout", target="tracks", visibility="public")
        repeat = wire("pf2e.check", "track-again", 1, actor="scout", target="tracks", visibility="public")
        start = wire(Operation.START.value, "start", 2, encounter_id=ENCOUNTER)
        strike = wire("combat.strike", "strike", 3, actor="scout", target="guard",
                      encounter_id=ENCOUNTER, weapon_id="sword", ready_trigger_id=None)
        recover = wire(CLOCK_ADVANCE, "recover", 4, rules=CLOCK_RULES_VERSION, target_tick=10)
        with patch(RNG, side_effect=[17, 5, 15, 2, 5, 3]) as rng:
            with self.assertRaises(McpError):
                self.player_check(first | {"parameters": {"modifier": 30}})
            rng.assert_not_called()
            self.player_check(first)
            self.player_check(repeat)
            with self.assertRaises(McpError):
                self.player_check(start)
            started = self.gm_command(start)
            begin = prepare_economy(
                self.repo,
                Command.from_mapping(wire(Operation.BEGIN_TURN.value, "begin", 3,
                                          actor="scout", encounter_id=ENCOUNTER)),
                ActorAccess(CAMPAIGN, "gm", Role.TRUSTED_GM), self.battlefield,
            )
            self.pending = (begin,)
            struck = self.gm_command(strike)
            with self.assertRaises(McpError):
                self.player_check(recover)
            recovered = self.gm_command(recover)
            self.assertEqual(rng.call_count, 6)
        reopened = self.open_repository()
        with reopened.transaction() as tx:
            committed_strike = next(event for event in tx.events(CAMPAIGN)
                                    if event.event_id == struck["event_id"])
        self.pending = tuple(EventEnvelope(**item) for item in committed_strike.payload["pending"])
        self.bind(reopened)
        with patch(RNG, side_effect=AssertionError("unexpected random draw")) as rng:
            self.assertEqual(self.player_check(first), {"result": {"status": "committed"}})
            self.assertEqual(self.gm_command(start), started)
            self.assertEqual(self.gm_command(strike), struck)
            self.assertEqual(self.gm_command(recover), recovered)
            status = self.mcp.call_tool(self.session, "get_action_status", {
                "actor_id": "scout", "action_id": "action-track",
            })
            self.assertEqual(status["status"], "committed")
            page = self.mcp.call_tool(self.session, "list_events", {"cursor": None, "limit": 10})
            self.assertEqual([item["kind"] for item in page["items"]], ["check", "check"])
            state = load_combat(reopened, CAMPAIGN, ENCOUNTER, self.battlefield)
            self.assertEqual(state.encounter.combatant("scout").actions, 2)
            self.assertEqual(state.fighter("guard").hp, 26)
            with reopened.transaction() as tx:
                events = tx.events(CAMPAIGN)
                self.assertEqual(len(events), 5)
                self.assertTrue(all(tx.receipt(CAMPAIGN, event.receipt_id) for event in events[:-1]))
                self.assertIsNone(events[-1].receipt_id)
                self.assertNotIn("receipt_id", recovered)
                self.assertEqual(recovered["revision"], 5)
                self.assertEqual(tx.completed_command(CAMPAIGN, recover["request_id"])["result"], recovered)
            self.assertEqual(replay_clock(CAMPAIGN, events).tick, 10)
            rng.assert_not_called()

    def test_production_rng_receipt_survives_reopening(self):
        command = wire("pf2e.check", "track", 0, actor="scout", target="tracks", visibility="public")
        self.player_check(command)
        repo = self.open_repository()
        with repo.transaction() as tx:
            event, = tx.events(CAMPAIGN)
            receipt = tx.receipt(CAMPAIGN, event.receipt_id)
        self.assertIn(receipt["check"]["final_degree"], {
            "critical_failure", "failure", "success", "critical_success",
        })
        self.bind(repo)
        with patch(RNG) as rng:
            self.assertEqual(self.player_check(command), {"result": {"status": "committed"}})
            rng.assert_not_called()

    def test_receipt_linked_update_survives_restart(self):
        first = wire("pf2e.check", "track", 0, actor="scout", target="tracks", visibility="public")
        self.player_check(first)
        with self.repo.transaction() as tx:
            mechanical, = tx.events(CAMPAIGN)
        command = Command.from_mapping(wire(
            ACTION, "narrate", 1, visibility="public", rules=VERSION,
            text="The party records signs of passage.", source_receipt=mechanical.receipt_id,
        ))
        with self.assertRaises(ContractError):
            record_update(self.repo, command, ActorAccess(CAMPAIGN, "player", Role.PLAYER))
        access = ActorAccess(CAMPAIGN, "gm", Role.TRUSTED_GM)
        with patch(RNG, side_effect=AssertionError("continuity drew dice")):
            result = record_update(self.repo, command, access)
        reopened = self.open_repository()
        self.assertEqual(record_update(reopened, command, access), result)
        with reopened.transaction() as tx:
            original, update = tx.events(CAMPAIGN)
            self.assertEqual(update.causation_id, original.event_id)
            self.assertEqual(update.in_world_time, original.in_world_time)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 2)
            self.assertIsNone(update.receipt_id)
            self.assertEqual(update.payload["source_receipt"], original.receipt_id)
            self.assertIn("check", tx.receipt(CAMPAIGN, original.receipt_id))
            self.assertEqual(tx.completed_command(CAMPAIGN, command.request_id)["result"], result)
            self.assertNotIn("receipt_id", result)

    def test_distinct_inventory_effects_and_exact_retry(self):
        initial = Inventory((Account("porter", 50, strength=0),),
                            (Item("shield", "porter", "shield", durability=Durability(5, 20, 10, 20)),))

        def loader(cmd, history):
            return replay_inventory(history, CAMPAIGN) or initial

        access = ActorAccess(CAMPAIGN, "gm", Role.TRUSTED_GM)
        with patch(RNG, side_effect=AssertionError("inventory drew dice")):
            for index in range(2):
                cmd = Command.from_mapping(wire(
                    INVENTORY_APPLY, f"damage-{index}", index, rules=INVENTORY_RULES_VERSION,
                    operation="damage", item_id="shield", amount=8,
                ))
                result = apply_inventory(self.repo, cmd, access, loader)
                self.assertEqual(apply_inventory(self.open_repository(), cmd, access, loader), result)
                with self.repo.transaction() as tx:
                    events = tx.events(CAMPAIGN)
                    self.assertEqual(len(events), index + 1)
                    self.assertEqual(tx.campaign_revision(CAMPAIGN), index + 1)
                    self.assertIsNone(events[-1].receipt_id)
                    self.assertEqual(result, {"status": "committed", "revision": index + 1,
                                              "event_id": events[-1].event_id})
                    self.assertEqual(tx.completed_command(CAMPAIGN, cmd.request_id)["result"], result)
                    self.assertEqual(replay_inventory(events, CAMPAIGN).item("shield").durability.hp,
                                     20 - 3 * (index + 1))

    def test_legacy_clock_retry_preserves_history_before_new_step(self):
        request = wire(CLOCK_ADVANCE, "legacy", 0, rules=CLOCK_RULES_VERSION, target_tick=5)
        event = EventEnvelope(1, "legacy-event", CAMPAIGN, 1, None, "gm", CLOCK_RULES_VERSION,
                              5, "secret", "legacy-id", "clock.advanced", {}, "synthetic campaign clock")
        old = {"status": "committed", "receipt_id": event.receipt_id, "event_id": event.event_id,
               "event_type": event.event_type, "in_world_time": 5}
        receipt = {"step": event.event_type, "in_world_time": 5, "payload": {}}
        with self.repo.transaction() as tx:
            cmd = Command.from_mapping(request)
            tx.reserve(cmd)
            tx.commit_outcome(cmd, event, receipt, old)
        self.bind(self.open_repository())
        with patch(RNG, side_effect=AssertionError("clock drew dice")):
            self.assertEqual(self.gm_command(request), old)
            new = self.gm_command(wire(CLOCK_ADVANCE, "next", 1, rules=CLOCK_RULES_VERSION, target_tick=8))
            self.assertEqual(self.gm_command(request), old)
        with self.repo.transaction() as tx:
            first, second = tx.events(CAMPAIGN)
            self.assertEqual(first, event)
            self.assertEqual(tx.receipt(CAMPAIGN, event.receipt_id), receipt)
            self.assertIsNone(second.receipt_id)
            self.assertEqual(new["revision"], 2)
            self.assertEqual(replay_clock(CAMPAIGN, (first, second)).tick, 8)

    def test_fresh_player_session_resumes_and_commits_next_action(self):
        first = wire("pf2e.check", "track", 0, actor="scout", target="tracks", visibility="public")
        self.player_check(first)
        page = {"cursor": None, "limit": 10}
        before = self.mcp.call_tool(self.session, "list_events", page)
        self.assertEqual(len(before["items"]), 1)

        self.bind(self.open_repository())
        token, session = self.auth.issue("player")
        self.directory.sessions[session.digest] = session
        resumed = McpSession(CAMPAIGN, self.headers["player"] | {"Authorization": f"Bearer {token}"})
        self.assertEqual(self.mcp.call_tool(resumed, "list_events", page), before)
        with patch(RNG, side_effect=AssertionError("retry drew again")):
            self.assertEqual(self.mcp.call_tool(resumed, "submit_command", {"command": first}),
                             {"result": {"status": "committed"}})
        second = wire("pf2e.check", "track-again", 1, actor="scout", target="tracks", visibility="public")
        self.assertEqual(self.mcp.call_tool(resumed, "submit_command", {"command": second}),
                         {"result": {"status": "committed"}})
        after = self.mcp.call_tool(resumed, "list_events", page)
        self.assertEqual(len(after["items"]), 2)
        self.assertEqual(after["items"][0], before["items"][0])


class PracticeCampaignTests(PracticeCampaign, unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "campaign.sqlite"
        super().setUp()

    def open_repository(self):
        return SQLiteRepository(self.path)


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "disposable PostgreSQL DSN not configured")
class PostgresPracticeCampaignTests(test_parity.DisposablePostgres, PracticeCampaign, unittest.TestCase):
    def setUp(self):
        self.setup_postgres()
        super().setUp()

    def open_repository(self):
        return PostgresRepository(self.connect, schema=self.schema, migrate=False)
