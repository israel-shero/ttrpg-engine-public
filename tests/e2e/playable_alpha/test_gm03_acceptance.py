"""GM-03 unscripted synthetic PF2e gameplay acceptance tests."""

from __future__ import annotations

import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.operations import test_staging_mcp as staging
from ttrpg_engine.operations.runtime_gateway import CAMPAIGN, build_runtime_gateway
from ttrpg_engine.storage.sqlite import SQLiteRepository


class GM03PlayableAlphaAcceptanceTests(unittest.TestCase):
    request = staging.StagingMcpTests.request
    rpc = staging.StagingMcpTests.rpc
    tool = staging.StagingMcpTests.tool

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = Path(self._dir.name) / "gm03.sqlite"
        self.player = secrets.token_urlsafe(32)
        self.gm = secrets.token_urlsafe(32)
        self.key = secrets.token_bytes(32)
        with SQLiteRepository(self.db_path).transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        self.token = self.player
        self._reopen()

    def _reopen(self) -> None:
        self.app = build_runtime_gateway(
            SQLiteRepository(self.db_path),
            self.key,
            player_token=self.player,
            operator_token=self.gm,
            allowed_host=staging.HOST,
        )

    def test_unscripted_multi_turn_exploration_retry_restart_and_isolation(self) -> None:
        # 1. Player cannot declare checks
        self.token = self.player
        denied = self.rpc(
            staging.rpc(
                "tools/call",
                name="issue_exploration_check",
                arguments={"decision": "ridge_scan", "target": "ridge", "revision": 0, "dc": 15},
            )
        )
        self.assertIn("error", denied)

        # 2. GM declares first novel check
        self.token = self.gm
        issued_1 = self.tool("issue_exploration_check", decision="ridge_scan", target="crossing", revision=0, dc=15)
        self.assertTrue(issued_1)

        # 3. Player discovers pending check and executes it with authoritative RNG
        self.token = self.player
        pending_1 = self.tool("get_current_check")["structuredContent"]
        cmd_1 = pending_1["command"]
        with patch("secrets.randbelow", return_value=14) as rng:
            res_1 = self.tool("submit_command", command=cmd_1)["structuredContent"]
            rng.assert_called_once_with(20)
        receipt_1 = res_1["result"]["public_receipt_id"]

        # 4. Exact retry after simulated lost response returns same receipt without re-rolling
        with patch("secrets.randbelow") as rng_retry:
            retry_1 = self.tool("submit_command", command=cmd_1)["structuredContent"]
            rng_retry.assert_not_called()
        self.assertEqual(retry_1["result"]["public_receipt_id"], receipt_1)

        # 5. Restart gateway against same DB and verify continuity
        self._reopen()
        fetched_1 = self.tool("get_public_receipt", receipt_id=receipt_1)["structuredContent"]
        self.assertTrue(fetched_1)

        # 6. GM declares second novel check at revision 1
        self.token = self.gm
        issued_2 = self.tool("issue_exploration_check", decision="ford_check", target="crossing", revision=1, dc=18)
        self.assertTrue(issued_2)

        # 7. Player executes second check
        self.token = self.player
        cmd_2 = self.tool("get_current_check")["structuredContent"]["command"]
        with patch("secrets.randbelow", return_value=5) as rng2:
            res_2 = self.tool("submit_command", command=cmd_2)["structuredContent"]
            rng2.assert_called_once_with(20)
        self.assertNotEqual(res_2["result"]["public_receipt_id"], receipt_1)


if __name__ == "__main__":
    unittest.main()
