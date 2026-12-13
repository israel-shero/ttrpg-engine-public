"""Acceptance checks for durable synthetic PF2e Remaster grant issuance."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from tests.commands.test_persistent_service import CAMPAIGN, GM, PLAYER, RANDOM, command
from ttrpg_engine.commands import CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import ContractError, Visibility
from ttrpg_engine.storage.sqlite import SQLiteRepository


class RuntimeGrantTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "synthetic.sqlite"
        self.repo = SQLiteRepository(self.path)
        with self.repo.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        self.grants = DurableCheckGrants(self.repo)
        self.policy = RuntimeCheckPolicy("owner", frozenset({"door"}), frozenset({3}), 1)

    def declare(self, request, revision=0):
        return command("pf2e.check", request=request, revision=revision, actor="scout",
                       target="door", visibility=Visibility.PUBLIC)

    def issue(self, cmd, issuer=GM, dc=15):
        self.grants.issue_runtime(cmd, self.policy, issuer, dc=dc, modifier=3, cost=1)

    def test_restart_and_exact_retry_charge_once(self):
        cmd = self.declare(1)
        with patch(RANDOM, return_value=9) as draw:
            self.issue(cmd)
            self.issue(cmd)
            with self.assertRaises(ContractError):
                self.issue(cmd, dc=16)
            reopened = SQLiteRepository(self.path)
            grants = DurableCheckGrants(reopened)
            self.assertEqual(grants.current_runtime(CAMPAIGN), cmd)
            draw.assert_not_called()
            resolve = check_handler(CommandService(reopened), grants.lookup)
            result = resolve(cmd, PLAYER)
            self.assertEqual(result, resolve(cmd, PLAYER))
            self.assertIsNone(grants.current_runtime(CAMPAIGN))
            with self.assertRaises(ContractError):
                self.issue(self.declare(2, revision=1))
            draw.assert_called_once_with(20)
        with reopened.transaction() as tx:
            events = tx.events(CAMPAIGN)
            self.assertEqual(len(events), 1)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
            self.assertEqual(events[0].payload["action_cost"], 1)
            self.assertIsNotNone(tx.receipt(CAMPAIGN, events[0].receipt_id))

    def test_racing_distinct_grants_leave_one_declaration(self):
        ready = Barrier(2)
        def attempt(n):
            cmd = self.declare(n)
            ready.wait(timeout=5)
            try:
                self.issue(cmd)
            except ContractError:
                return None
            return cmd
        with patch(RANDOM) as draw, ThreadPoolExecutor(2) as pool:
            winners = [cmd for cmd in pool.map(attempt, (1, 2)) if cmd]
            self.assertEqual(winners, [self.grants.current_runtime(CAMPAIGN)])
            draw.assert_not_called()

    def test_invalid_issuance_leaves_no_declaration(self):
        with patch(RANDOM) as draw:
            for cmd, issuer, dc in [(self.declare(1), PLAYER, 15),
                                    (self.declare(1), GM, 90),
                                    (self.declare(1, revision=1), GM, 15)]:
                with self.assertRaises(ContractError):
                    self.issue(cmd, issuer, dc)
            self.assertIsNone(self.grants.current_runtime(CAMPAIGN))
            draw.assert_not_called()
