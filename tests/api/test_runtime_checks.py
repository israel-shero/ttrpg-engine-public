"""Authenticated runtime issuance and receipt recovery on synthetic SQLite."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.api.test_api import _FakeDirectory
from tests.commands.test_persistent_service import RANDOM, command
from ttrpg_engine.api import API_VERSION, ServiceAPI
from ttrpg_engine.api.service import GrantedCheckExecutor
from ttrpg_engine.commands import CommandService
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.security import AccessDenied, CampaignAuthorization, Membership
from ttrpg_engine.storage.sqlite import SQLiteRepository


class RuntimeApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = SQLiteRepository(Path(temp.name) / "test.sqlite")
        with repo.transaction() as tx:
            tx.create_campaign("synthetic")
        self.directory = _FakeDirectory({}, {})
        auth = CampaignAuthorization(self.directory, token_key=b"k" * 32, clock=lambda: 100)
        self.headers = {}
        for principal, role in (("gm", Role.TRUSTED_GM), ("owner", Role.PLAYER)):
            token, session = auth.issue(principal)
            self.directory._sessions[session.digest] = session
            self.directory._memberships["synthetic", principal] = Membership(
                "synthetic", principal, role, frozenset({"hero"}))
            self.headers[principal] = {"Authorization": "Bearer " + token, "X-Forwarded-Proto": "https"}
        policy = RuntimeCheckPolicy("owner", frozenset({None}), frozenset({2}), 2)
        grants = DurableCheckGrants(repo)
        self.api = ServiceAPI(auth=auth, repository=repo, runtime_grants=grants,
                              runtime_check_policy=lambda camp, actor: policy if actor == "hero" else None,
                              command_service=GrantedCheckExecutor(CommandService(repo), grants.lookup))
        self.cmd = command("pf2e.check", request=1, revision=0, actor="hero",
                           visibility=Visibility.PUBLIC).to_mapping()
        self.body = {"api_version": API_VERSION, "command": self.cmd}
        self.issue_body = json.dumps(self.body | {"dc": 15, "modifier": 2, "cost": 1})

    def test_role_discovery_and_postcommit_delivery(self):
        player = self.headers["owner"]
        with patch(RANDOM, return_value=10) as draw:
            self.assertEqual(self.api.issue_runtime_check(player, self.issue_body).status_code, 403)
            self.assertTrue(self.api.issue_runtime_check(self.headers["gm"], self.issue_body).ok)
            view = self.api.get_current_runtime_check(player, campaign_id="synthetic", actor_id="hero")
            self.assertEqual(view.data, {"command": self.cmd})
            self.assertEqual(self.api.get_current_runtime_check(player, campaign_id="synthetic").status_code, 403)
            draw.assert_not_called()
            with patch.object(self.api, "_public_view", side_effect=AccessDenied):
                response = self.api.submit_command(player, json.dumps(self.body))
            self.assertEqual(response.data, {"result": {"status": "committed"}})
            retry = self.api.submit_command(player, json.dumps(self.body))
            receipt = retry.data["result"]["public_receipt_id"]
            self.assertTrue(self.api.get_public_receipt(player, campaign_id="synthetic", receipt_id=receipt).ok)
            draw.assert_called_once_with(20)

    def test_missing_owner_and_foreign_campaign(self):
        del self.directory._memberships["synthetic", "owner"]
        with patch(RANDOM) as draw:
            self.assertEqual(self.api.issue_runtime_check(self.headers["gm"], self.issue_body).status_code, 403)
            foreign = self.issue_body.replace('"synthetic"', '"foreign"')
            self.assertEqual(self.api.issue_runtime_check(self.headers["gm"], foreign).status_code, 403)
            draw.assert_not_called()
