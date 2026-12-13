"""Exercise the authenticated bounded encounter transport on both stores."""

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import call, patch

from tests.operations import test_runtime_gateway as gateway
from tests.operations import test_staging_mcp as staging
from tests.storage.postgres.test_parity import DisposablePostgres
from ttrpg_engine.combat.runtime_encounter import ACTOR, OPPONENT
from ttrpg_engine.commands.grants import DurableCheckGrants
from ttrpg_engine.operations.runtime_gateway import CAMPAIGN, build_runtime_gateway
from ttrpg_engine.storage.postgres import PostgresRepository

RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"


class EncounterGatewayTests(unittest.TestCase):
    request = gateway.RuntimeGatewayTests.request
    rpc = gateway.RuntimeGatewayTests.rpc
    tool = gateway.RuntimeGatewayTests.tool
    prepare_repository = gateway.RuntimeGatewayTests.prepare_repository
    names = gateway.RuntimeGatewayTests.names

    def setUp(self):
        self.now = 1200
        gateway.RuntimeGatewayTests.setUp(self)

    def reopen(self):
        self.app = build_runtime_gateway(
            self.repository(), self.key, player_token=self.player, operator_token=self.gm,
            allowed_host=staging.HOST, clock=lambda: self.now,
        )

    def view(self):
        return self.tool("get_encounter")["structuredContent"]

    def act(self, name, request_id, **args):
        args = {"request_id": request_id, "window": self.view()["window"], **args}
        result = self.tool(name, **args)
        self.assertNotIn("isError", result, result)
        self.assertEqual(result["structuredContent"], {
            "status": "committed", "action": name.removeprefix("encounter_").removesuffix("_encounter"),
        })
        return args

    def issue(self, decision, revision):
        return self.tool("issue_exploration_check", decision=decision, target="trail", dc=15, revision=revision)

    def events(self):
        with self.repository().transaction() as tx:
            result = tx.events(CAMPAIGN)
            self.assertEqual(len(result), tx.campaign_revision(CAMPAIGN))
            return result

    def start(self):
        self.token = self.gm
        with patch(RANDOM, side_effect=[18, 0]) as draw:
            args = self.act("start_encounter", "initiative")
            self.assertEqual(draw.call_args_list, [call(20), call(20)])
        self.act("advance_encounter", "first-turn")
        self.token = self.player
        return args

    def test_role_discovery_and_transport_boundaries(self):
        names = self.names()
        self.assertTrue({"get_encounter", "encounter_stride", "encounter_step", "encounter_strike",
                         "get_exploration_grant", "resolve_exploration_grant", "submit_command"} <= names)
        self.assertFalse({"start_encounter", "advance_encounter", "conclude_encounter",
                          "issue_exploration_check"} & names)
        self.assertEqual(self.view(), {"phase": "exploration", "encounter": None, "window": None})
        self.token = self.gm
        gm_window = self.view()["window"]
        self.assertRegex(gm_window, r"^[0-9a-f]{64}$")
        self.assertNotIn("resolve_exploration_grant", self.names())
        self.token = self.player
        args = {"request_id": "forbidden", "window": gm_window}
        message = staging.rpc("tools/call", name="start_encounter", arguments=args)
        with patch(RANDOM) as draw:
            self.assertIn("error", self.rpc(message))
            self.assertEqual(self.request("POST", "/mcp", message, authenticated=False)[0], 401)
            self.assertEqual(self.request("POST", "/mcp", message, HTTP_HOST="foreign.invalid")[0], 403)
            self.assertTrue(self.tool("encounter_strike", **args)["isError"])
            self.assertEqual(self.events(), ())
            draw.assert_not_called()

    def test_encounter_replay_and_exploration_continuity(self):
        self.token = self.gm
        self.assertEqual(self.issue("before", 0)["structuredContent"], {"status": "issued"})
        self.token = self.player
        legacy = self.tool("get_current_check")["structuredContent"]["command"]
        with patch(RANDOM, return_value=13):
            prior = self.tool("submit_command", command=legacy)["structuredContent"]
        public_id = prior["result"]["public_receipt_id"]
        self.start()
        view = self.view()
        self.assertEqual(view["phase"], "active")
        self.assertEqual(set(view), {"phase", "encounter", "window"})
        self.assertEqual(view["encounter"]["owned_actor"], {"actor_id": ACTOR, "hp": 24, "actions": 3})
        for participant in view["encounter"]["participants"]:
            self.assertEqual(set(participant), {"actor_id", "position", "conditions"})
        with patch(RANDOM) as draw:
            self.assertTrue(self.tool("encounter_strike", request_id="too-far", window=view["window"])["isError"])
            movement = self.act("encounter_stride", "approach", path=[[1, 2], [2, 2], [3, 2]])
            draw.assert_not_called()
        self.reopen()
        self.assertEqual(self.view()["encounter"]["owned_actor"]["actions"], 2)
        with patch(RANDOM, side_effect=[19, 2]) as draw:
            strike = self.act("encounter_strike", "hit")
            self.assertEqual(draw.call_args_list, [call(20), call(6)])
        self.reopen()
        self.assertEqual(self.view()["encounter"]["owned_actor"]["actions"], 1)
        self.token = self.gm
        gm = self.view()
        guard = next(p for p in gm["encounter"]["participants"] if p["actor_id"] == OPPONENT)
        self.assertEqual(guard["hp"], 14)
        self.assertTrue(self.issue("during", gm["revision"])["isError"])
        with patch(RANDOM) as draw:
            self.act("advance_encounter", "guard-turn")
            self.act("encounter_step", "guard-step", path=[[4, 2], [4, 3]])
            self.act("conclude_encounter", "finish")
            self.now += 180
            self.reopen()
            self.token = self.player
            self.assertEqual(self.view()["phase"], "ended")
            self.assertIsNone(self.view()["window"])
            for name, args in [("encounter_stride", movement), ("encounter_strike", strike)]:
                self.assertEqual(self.tool(name, **args)["structuredContent"], {
                    "status": "committed", "action": name.removeprefix("encounter_"),
                })
                self.assertTrue(self.tool(name, **(args | {"request_id": "new"}))["isError"])
            self.assertEqual(self.tool("submit_command", command=legacy)["structuredContent"], prior)
            self.assertEqual(self.tool("get_public_receipt", receipt_id=public_id)["structuredContent"]["id"], public_id)
            draw.assert_not_called()
        self.token = self.gm
        revision = self.view()["revision"]
        self.assertEqual(self.issue("after", revision)["structuredContent"], {"status": "issued"})
        raw = self.tool("get_current_check")["structuredContent"]["command"]
        self.token = self.player
        self.assertEqual(self.tool("get_current_check")["structuredContent"], {"command": None})
        grant = self.tool("get_exploration_grant")["structuredContent"]["grant"]
        self.assertEqual(set(grant), {"handle", "target"})
        self.assertEqual(grant["target"], "trail")
        handle = grant["handle"]
        before = self.events()
        with patch(RANDOM) as draw:
            self.assertTrue(self.tool("submit_command", command=raw)["isError"])
            self.assertTrue(self.tool("resolve_exploration_grant", handle=handle + "x")["isError"])
            self.assertEqual(self.events(), before)
            draw.assert_not_called()
        with patch(RANDOM, return_value=13) as draw:
            result = self.tool("resolve_exploration_grant", handle=handle)["structuredContent"]
            self.assertEqual(draw.call_count, 1)
            self.assertEqual(result["result"]["status"], "committed")
            receipt_id = result["result"]["public_receipt_id"]
            receipt = self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"]
            self.assertEqual(set(receipt), {"id", "status", "degree"})
            self.reopen()
            self.assertEqual(self.tool("resolve_exploration_grant", handle=handle)["structuredContent"], result)
            self.assertEqual(draw.call_count, 1)
        self.assertEqual(self.tool("get_exploration_grant")["structuredContent"], {"grant": None})
        self.assertEqual(len(self.events()), revision + 1)
        self.assertNotIn("revision", json.dumps(self.view()))

    def test_hidden_grant_legacy_denials_use_same_history_read(self):
        self.start()
        self.token = self.gm
        self.act("conclude_encounter", "end")
        revision = self.view()["revision"]
        self.assertEqual(self.issue("hidden-revision", revision)["structuredContent"], {"status": "issued"})
        raw = self.tool("get_current_check")["structuredContent"]["command"]
        self.token = self.player
        self.assertEqual(self.tool("get_current_check")["structuredContent"], {"command": None})
        repo = self.repository()
        with repo.transaction() as tx:
            tx_type = type(tx)
            before = (tx.events(CAMPAIGN), tx.campaign_revision(CAMPAIGN),
                      tx.action_grant(CAMPAIGN, raw["action_id"]))
        original = tx_type.events
        reads = []

        def observe(tx, campaign):
            reads.append(campaign)
            return original(tx, campaign)

        responses = []
        with patch(RANDOM) as draw:
            for guess in (revision, 0, revision + 1):
                with patch.object(tx_type, "events", observe):
                    reads.clear()
                    responses.append(self.tool("submit_command", command=raw | {"expected_revision": guess}))
                    self.assertEqual(reads, [CAMPAIGN])
            self.assertTrue(responses[0]["isError"])
            self.assertEqual(responses[0]["structuredContent"]["error"]["code"], "access_denied")
            self.assertEqual(responses, [responses[0]] * len(responses))
            draw.assert_not_called()
        with repo.transaction() as tx:
            self.assertEqual((tx.events(CAMPAIGN), tx.campaign_revision(CAMPAIGN),
                              tx.action_grant(CAMPAIGN, raw["action_id"])), before)
            self.assertIsNone(tx.completed_command(CAMPAIGN, raw["request_id"]))
        handle = self.tool("get_exploration_grant")["structuredContent"]["grant"]["handle"]
        with patch(RANDOM, return_value=13) as draw:
            result = self.tool("resolve_exploration_grant", handle=handle)["structuredContent"]
            self.assertEqual(result["result"]["status"], "committed")
            self.assertEqual(draw.call_count, 1)

    def test_expired_and_tampered_windows_rejected_without_rng(self):
        self.token = self.gm
        expired = self.view()["window"]
        self.now += 120
        with patch(RANDOM) as draw:
            self.assertTrue(self.tool("start_encounter", request_id="expired", window=expired)["isError"])
            self.assertTrue(self.tool("start_encounter", request_id="tampered", window="0" * 64)["isError"])
            self.assertEqual(self.events(), ())
            draw.assert_not_called()
        args = self.start()
        self.token = self.gm
        self.now += 180
        self.reopen()
        with patch(RANDOM) as draw:
            self.assertEqual(self.tool("start_encounter", **args)["structuredContent"],
                             {"status": "committed", "action": "start"})
            self.assertTrue(self.tool("start_encounter", **(args | {"request_id": "different"}))["isError"])
            self.assertEqual(len(self.events()), 2)
            draw.assert_not_called()

    def test_start_wins_after_grant_phase_snapshot(self):
        self.token = self.gm
        window = self.view()["window"]
        paused, resume = Event(), Event()
        original = DurableCheckGrants.issue_runtime

        def delayed(grants, *args, **kwargs):
            paused.set()
            if not resume.wait(timeout=15):
                raise RuntimeError("test synchronization failed")
            return original(grants, *args, **kwargs)

        with patch.object(DurableCheckGrants, "issue_runtime", delayed):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.issue, "stale-grant", 0)
                try:
                    self.assertTrue(paused.wait(timeout=15))
                    with patch(RANDOM, side_effect=[18, 0]) as draw:
                        self.assertEqual(self.tool("start_encounter", request_id="start-first", window=window)
                                         ["structuredContent"], {"status": "committed", "action": "start"})
                        self.assertEqual(draw.call_count, 2)
                finally:
                    resume.set()
                self.assertTrue(future.result(timeout=30)["isError"])
        self.assertEqual(len(self.events()), 1)
        self.token = self.player
        self.assertEqual(self.tool("get_exploration_grant")["structuredContent"], {"grant": None})

    def test_grant_wins_against_previous_encounter_window(self):
        self.token = self.gm
        window = self.view()["window"]
        with patch(RANDOM) as draw:
            self.assertEqual(self.issue("grant-first", 0)["structuredContent"], {"status": "issued"})
            self.assertTrue(self.tool("start_encounter", request_id="start-second", window=window)["isError"])
            self.assertEqual(self.events(), ())
            draw.assert_not_called()
        self.token = self.player
        self.assertEqual(self.tool("get_exploration_grant")["structuredContent"]["grant"]["target"], "trail")

    def test_start_races_exploration_issuance(self):
        self.token = self.gm
        window = self.view()["window"]
        barrier = Barrier(2)

        def run(name, arguments):
            barrier.wait(timeout=10)
            return self.tool(name, **arguments)

        with patch(RANDOM, side_effect=[18, 0]) as draw:
            with ThreadPoolExecutor(max_workers=2) as pool:
                start = pool.submit(run, "start_encounter", {"request_id": "race-start", "window": window})
                issue = pool.submit(run, "issue_exploration_check",
                                    {"decision": "race-check", "revision": 0, "target": "trail", "dc": 15})
                a, b = start.result(timeout=30), issue.result(timeout=30)
            self.assertNotEqual(bool(a.get("isError")), bool(b.get("isError")), (a, b))
            if a.get("isError"):
                self.assertEqual(b["structuredContent"], {"status": "issued"})
                self.assertEqual(self.events(), ())
                draw.assert_not_called()
                self.token = self.player
                self.assertIsNotNone(self.tool("get_exploration_grant")["structuredContent"]["grant"])
            else:
                self.assertEqual(a["structuredContent"], {"status": "committed", "action": "start"})
                self.assertEqual(len(self.events()), 1)
                self.assertEqual(draw.call_count, 2)
                self.token = self.player
                self.assertEqual(self.tool("get_exploration_grant")["structuredContent"], {"grant": None})


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "requires disposable PostgreSQL")
class PostgresEncounterGatewayTests(DisposablePostgres, EncounterGatewayTests):
    def prepare_repository(self):
        self.setup_postgres()
        self.repository = lambda: PostgresRepository(self.connect, schema=self.schema, migrate=False)
