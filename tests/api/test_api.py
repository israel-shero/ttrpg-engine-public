"""Tests for the authenticated typed service API (API-01)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from ttrpg_engine.api import API_VERSION, MAX_REQUEST_BYTES, ServiceAPI
from ttrpg_engine.contracts import Command, Role
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.security import CampaignAuthorization, Membership, Session
from ttrpg_engine.storage.sqlite import SQLiteRepository


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class _FakeDirectory:
    def __init__(self, sessions: dict[bytes, Session], memberships: dict[tuple[str, str], Membership]) -> None:
        self._sessions = sessions
        self._memberships = memberships

    def session(self, digest: bytes) -> Session | None:
        return self._sessions.get(digest)

    def membership(self, campaign_id: str, principal_id: str) -> Membership | None:
        return self._memberships.get((campaign_id, principal_id))


class _FakeCommandService:
    def __init__(self, repo: _FakeRepo) -> None:
        self._repo = repo

    def execute(self, command, *, access):  # type: ignore[no-untyped-def]
        if command.request_id in self._repo.idempotency:
            return self._repo.idempotency[command.request_id]
        result = {
            "campaign_id": command.campaign_id,
            "request_id": command.request_id,
            "actor_id": command.actor_id,
            "action": command.action,
            "status": "committed",
        }
        self._repo.idempotency[command.request_id] = result
        return result


class _FakeRepo:
    def __init__(self) -> None:
        self.idempotency: dict[str, dict[str, object]] = {}
        self.events: list[EventEnvelope] = []

    def get_idempotency_record(self, campaign_id: str, request_id: str) -> dict[str, object] | None:
        return self.idempotency.get(request_id)

    def list_events(self, campaign_id: str, *, after_sequence: int = 0, limit: int = 20) -> list[EventEnvelope]:
        filtered = [e for e in self.events if e.campaign_id == campaign_id and e.sequence > after_sequence]
        return filtered[:limit]


class _ExplodingCommandService:
    def execute(self, command, *, access):  # type: ignore[no-untyped-def]
        raise RuntimeError("secret-db-password-leak")


class TestServiceAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _FakeRepo()
        sessions: dict[bytes, Session] = {}
        self.directory = _FakeDirectory(
            sessions=sessions,
            memberships={
                ("camp-1", "player-1"): Membership(
                    campaign_id="camp-1",
                    principal_id="player-1",
                    role=Role.PLAYER,
                    actor_ids=frozenset({"hero-1"}),
                )
            },
        )
        self.auth = CampaignAuthorization(self.directory, token_key=b"k" * 32, clock=lambda: 1000.0)
        self.token, session = self.auth.issue("player-1")
        sessions[session.digest] = session
        self.api = ServiceAPI(
            auth=self.auth,
            command_service=_FakeCommandService(self.repo),
            repository=self.repo,
            require_tls=True,
        )
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Forwarded-Proto": "https",
        }

    def _command_body(self, *, request_id: str = "req-1", api_version: str = API_VERSION) -> str:
        return json.dumps(
            {
                "api_version": api_version,
                "command": {
                    "schema_version": 1,
                    "campaign_id": "camp-1",
                    "intent_id": "intent-1",
                    "request_id": request_id,
                    "action_id": "act-1",
                    "expected_revision": 0,
                    "action": "pf2e.check",
                    "actor_id": "hero-1",
                    "target_id": None,
                    "rules_version": "2023-remaster",
                    "visibility": "public",
                    "parameters": {},
                },
            }
        )

    def test_authenticated_lifecycle_and_status_lookup(self) -> None:
        resp = self.api.submit_command(self.headers, self._command_body())
        self.assertTrue(resp.ok)
        self.assertEqual(resp.status_code, 200)

        # Status lookup after timeout
        status_resp = self.api.get_command_status(self.headers, campaign_id="camp-1", request_id="req-1")
        self.assertEqual(status_resp.status_code, 403)

        # Missing status returns 404
        missing = self.api.get_command_status(self.headers, campaign_id="camp-1", request_id="req-missing")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.status_code, 403)

    def test_real_status_rechecks_current_role_and_actor_for_receipt_free_results(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = SQLiteRepository(Path(directory) / "status.sqlite")
            api = ServiceAPI(auth=self.auth, command_service=None, repository=repo)
            with repo.transaction() as tx:
                tx.create_campaign("camp-1")
                for index, visibility in enumerate(("public", "secret")):
                    cmd = Command.from_mapping(json.loads(self._command_body())["command"] | {
                        "action": "inventory.apply", "visibility": visibility,
                        "request_id": f"req-{index}", "intent_id": f"intent-{index}",
                        "action_id": f"slot-{index}", "expected_revision": index,
                    })
                    tx.reserve(cmd)
                    tx.commit_event_result(cmd, EventEnvelope(
                        1, f"event-{index}", "camp-1", index + 1, None, "hero-1",
                        cmd.rules_version, 0, visibility, None, "inventory.updated",
                        {"action_id": cmd.action_id}, "Synthetic rules",
                    ), {"status": "committed", "details": "GM only"})

            def status(request):
                return api.get_command_status(self.headers, campaign_id="camp-1", request_id=request)

            def action(slot):
                return api.get_action_status(self.headers, campaign_id="camp-1",
                                             actor_id="hero-1", action_id=slot)

            key = ("camp-1", "player-1")
            self.assertEqual(action("slot-0").data, {"status": "committed", "action_id": "slot-0"})
            self.assertEqual(action("slot-1").status_code, 404)
            self.assertEqual(status("req-0").status_code, 403)
            self.directory._memberships[key] = Membership(*key, Role.TRUSTED_GM)
            self.assertEqual(status("req-1").data["result"], {"status": "committed", "details": "GM only"})
            self.assertEqual(status("missing").status_code, 404)
            self.directory._memberships[key] = Membership(*key, Role.PLAYER)
            self.assertEqual(status("req-1").status_code, 403)
            self.assertEqual(action("slot-0").status_code, 403)

    def test_rejects_non_tls_and_unauthorized(self) -> None:
        no_tls = {"Authorization": f"Bearer {self.token}"}
        resp = self.api.submit_command(no_tls, self._command_body())
        self.assertFalse(resp.ok)
        self.assertEqual(resp.status_code, 403)

        bad_token = {"Authorization": "Bearer invalid", "X-Forwarded-Proto": "https"}
        resp2 = self.api.submit_command(bad_token, self._command_body())
        self.assertFalse(resp2.ok)
        self.assertEqual(resp2.status_code, 403)

    def test_rejects_oversized_and_bad_version(self) -> None:
        oversized = "x" * (MAX_REQUEST_BYTES + 1)
        resp = self.api.submit_command(self.headers, oversized)
        self.assertFalse(resp.ok)
        self.assertEqual(resp.status_code, 413)

        bad_ver = self.api.submit_command(self.headers, self._command_body(api_version="v99"))
        self.assertFalse(bad_ver.ok)
        self.assertEqual(bad_ver.status_code, 400)

    def test_no_sensitive_stack_traces_on_internal_error(self) -> None:
        exploding_api = ServiceAPI(
            auth=self.auth,
            command_service=_ExplodingCommandService(),
            repository=self.repo,
            require_tls=True,
        )
        resp = exploding_api.submit_command(self.headers, self._command_body())
        self.assertFalse(resp.ok)
        self.assertEqual(resp.status_code, 500)
        assert resp.error is not None
        self.assertNotIn("secret-db-password-leak", resp.error.message)
        self.assertEqual(resp.error.message, "Internal service error")

    def test_public_receipt_lookup_requires_transport_and_membership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository = SQLiteRepository(Path(directory) / "synthetic.sqlite")
            with repository.transaction() as transaction:
                transaction.create_campaign("camp-1")
            api = ServiceAPI(auth=self.auth, command_service=None, repository=repository)

            no_tls = {"Authorization": f"Bearer {self.token}"}
            for headers, campaign, status in (
                (no_tls, "camp-1", 403),
                (self.headers, "another-campaign", 403),
                (self.headers, "camp-1", 404),
            ):
                with self.subTest(campaign=campaign, status=status):
                    response = api.get_public_receipt(headers, campaign_id=campaign, receipt_id="missing")
                    self.assertEqual(response.status_code, status)
                    self.assertFalse(response.ok)


if __name__ == "__main__":
    unittest.main()
