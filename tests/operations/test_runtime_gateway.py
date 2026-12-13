"""Synthetic runtime MCP tests use the same HTTP transport as connected sessions."""
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.storage.postgres.test_parity import DisposablePostgres
from ttrpg_engine.storage.postgres import PostgresRepository
from tests.operations import test_staging_mcp as staging
from ttrpg_engine.operations.runtime_gateway import CAMPAIGN, build_runtime_gateway
from ttrpg_engine.storage.sqlite import SQLiteRepository


class RuntimeGatewayTests(unittest.TestCase):
    request = staging.StagingMcpTests.request
    rpc = staging.StagingMcpTests.rpc
    tool = staging.StagingMcpTests.tool

    def prepare_repository(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "session.sqlite"
        self.repository = lambda: SQLiteRepository(self.path)

    def setUp(self):
        self.prepare_repository()
        self.player = secrets.token_urlsafe(32)
        self.gm = secrets.token_urlsafe(32)
        self.key = secrets.token_bytes(32)
        with self.repository().transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        self.token = self.player
        self.reopen()

    def reopen(self):
        self.app = build_runtime_gateway(self.repository(), self.key, player_token=self.player,
                                         operator_token=self.gm, allowed_host=staging.HOST)

    def names(self):
        return {t["name"] for t in self.rpc(staging.rpc("tools/list"))["result"]["tools"]}

    def test_roles_and_denials_before_any_draw(self):
        issue = dict(decision="ford", target="crossing", revision=0, dc=14)
        with patch("secrets.randbelow") as draw:
            self.assertNotIn("issue_exploration_check", self.names())
            self.assertIn("error", self.rpc(staging.rpc("tools/call", name="issue_exploration_check", arguments=issue)))
            self.token = self.gm
            self.assertEqual(self.names(), {
                "issue_exploration_check", "get_current_check", "get_encounter",
                "start_encounter", "advance_encounter", "conclude_encounter",
                "encounter_stride", "encounter_step", "encounter_strike",
            })
            self.assertIn("error", self.rpc(staging.rpc("tools/call", name="submit_command", arguments={})))
            raw = json.dumps(staging.rpc("tools/call", name="issue_exploration_check", arguments=issue))
            ambiguous = raw.replace('"dc": 14', '"dc": 14, "dc": 25').encode()
            self.assertIn("error", self.request("POST", "/mcp", ambiguous)[2])
            for change in ({"target": "foreign"}, {"actor": "other"}, {"revision": True}, {"role": "gm"}):
                result = self.rpc(staging.rpc("tools/call", name="issue_exploration_check", arguments=issue | change))
                self.assertIn("error", result)
            self.assertEqual(self.tool("get_current_check")["structuredContent"], {"command": None, "revision": 0})
            draw.assert_not_called()
        with self.assertRaises(ValueError):
            build_runtime_gateway(self.repository(), self.key, player_token=self.player,
                                  operator_token=self.player, allowed_host=staging.HOST)

    def test_distinct_choices_and_restart_recovery(self):
        receipts = []
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", return_value=8) as roll:
            for revision, decision, target in [(0, "test-bridge-piles", "crossing"), (1, "follow-moss", "ruins")]:
                self.token = self.gm
                args = dict(decision=decision, revision=revision, target=target, dc=15)
                self.assertEqual(self.tool("get_current_check")["structuredContent"]["revision"], revision)
                self.assertEqual(self.tool("issue_exploration_check", **args)["structuredContent"], {"status": "issued"})
                self.assertEqual(self.tool("issue_exploration_check", **args)["structuredContent"], {"status": "issued"})
                self.reopen()
                self.token = self.player
                current = self.tool("get_current_check")["structuredContent"]
                self.assertEqual(set(current), {"command"})
                cmd = current["command"]
                self.assertEqual(cmd["target_id"], target)
                for changes in ({"actor_id": "other"}, {"campaign_id": "foreign"}, {"action_id": "ungranted"}):
                    self.assertTrue(self.tool("submit_command", command=cmd | changes)["isError"])
                self.assertEqual(roll.call_count, revision)
                result = self.tool("submit_command", command=cmd)["structuredContent"]["result"]
                self.reopen()
                self.assertEqual(self.tool("submit_command", command=cmd)["structuredContent"]["result"], result)
                receipt = self.tool("get_public_receipt", receipt_id=result["public_receipt_id"])["structuredContent"]
                self.assertEqual(set(receipt), {"id", "status", "degree"})
                receipts.append(receipt["id"])
                self.assertIsNone(self.tool("get_current_check")["structuredContent"]["command"])
                self.assertEqual(roll.call_count, revision + 1)
        self.assertEqual(len(set(receipts)), 2)
        with self.repository().transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 2)
            self.assertEqual(sum(e.payload["action_cost"] for e in tx.events(CAMPAIGN)), 2)

@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "requires disposable PostgreSQL")
class PostgresRuntimeTests(DisposablePostgres, RuntimeGatewayTests):
    def prepare_repository(self):
        self.setup_postgres()
        self.repository = lambda: PostgresRepository(self.connect, schema=self.schema, migrate=False)
