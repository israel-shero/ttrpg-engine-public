import io
import unittest
from contextlib import redirect_stderr
from dataclasses import replace

from ttrpg_engine.contracts import Command, Role
from ttrpg_engine.security import AccessDenied, CampaignAuthorization, Membership, Operation


def command(**overrides):
    return Command.from_mapping({
        "schema_version": 1, "campaign_id": "c1", "request_id": "req",
        "intent_id": "intent", "action_id": "slot", "expected_revision": 0,
        "action": "pf2e.check", "actor_id": "scout", "target_id": None,
        "rules_version": "r1", "visibility": "public", "parameters": {},
    } | overrides)


class FakeDirectory:
    def __init__(self):
        self.sessions = {}
        self.memberships = {}

    def session(self, digest):
        return self.sessions.get(digest)

    def membership(self, campaign_id, principal_id):
        return self.memberships.get((campaign_id, principal_id))


class CampaignAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.directory = FakeDirectory()
        self.now = 1000
        self.authorization = CampaignAuthorization(
            self.directory, token_key=bytes(range(32)), clock=lambda: self.now,
        )
        self.token, self.session = self.authorization.issue("fixture-player", lifetime=10)
        self.directory.sessions[self.session.digest] = self.session
        self.membership = Membership("c1", "fixture-player", Role.PLAYER, frozenset({"scout"}))
        self.directory.memberships["c1", "fixture-player"] = self.membership

    def test_player_is_bound_to_campaign_actor_and_operation(self):
        auth = self.authorization
        read = auth.authorize(self.token, "c1", Operation.PLAYER_READ)
        self.assertEqual(read.view_access().role, Role.PLAYER)
        write = auth.authorize(self.token, "c1", Operation.ACTOR_WRITE, actor_id="scout")
        self.assertEqual(write.command_access(command()).principal_id, "fixture-player")
        for invalid in (command(actor_id="other"), command(campaign_id="c2")):
            with self.assertRaises(AccessDenied):
                write.command_access(invalid)
        with self.assertRaises(AccessDenied):
            read.command_access(command())
        with self.assertRaises(AccessDenied):
            write.view_access()
        for campaign, op, actor in (
            ("c2", Operation.PLAYER_READ, None), ("c2", Operation.ACTOR_WRITE, "scout"),
            ("c1", Operation.GM_READ, None), ("c1", Operation.GM_WRITE, "scout"),
            ("c1", Operation.ACTOR_WRITE, "other"), ("c1", Operation.ACTOR_WRITE, None),
            ("c1", Operation.PLAYER_READ, "scout"), ("c1", "gm_read", None),
        ):
            with self.subTest(op=op), self.assertRaisesRegex(AccessDenied, "^Campaign access unavailable$"):
                auth.authorize(self.token, campaign, op, actor_id=actor)

    def test_gm_reads_can_request_only_the_public_view(self):
        auth = self.authorization
        self.directory.memberships["c1", "fixture-player"] = replace(self.membership, role=Role.TRUSTED_GM)
        self.assertEqual(auth.authorize(self.token, "c1", Operation.PLAYER_READ).view_access().role,
                         Role.PLAYER)
        self.assertEqual(auth.authorize(self.token, "c1", Operation.GM_READ).view_access().role,
                         Role.TRUSTED_GM)
        context = auth.authorize(self.token, "c1", Operation.GM_WRITE, actor_id="scout")
        self.assertEqual(context.command_access(command()).role, Role.TRUSTED_GM)
        self.assertEqual(context.audit_fields(), {
            "session_id": self.session.id, "campaign_id": "c1",
            "principal_id": "fixture-player", "operation": "gm_write",
        })
        self.assertNotIn(self.token, repr(context))
        self.assertNotIn(repr(self.session.digest), repr(self.session))

    def test_missing_revoked_expired_or_wrong_digest_fails_closed(self):
        auth = self.authorization
        for invalid in ("", "x" * 43, "not-a-wire-token"):
            with self.assertRaises(AccessDenied):
                auth.authorize(invalid, "c1", Operation.PLAYER_READ)
        for session in (replace(self.session, revoked=True), replace(self.session, digest=b"different")):
            self.directory.sessions[self.session.digest] = session
            with self.assertRaises(AccessDenied):
                auth.authorize(self.token, "c1", Operation.PLAYER_READ)
        self.directory.sessions[self.session.digest] = self.session
        self.now = 1010
        with self.assertRaises(AccessDenied):
            auth.authorize(self.token, "c1", Operation.PLAYER_READ)

    def test_membership_is_refreshed_and_backend_failures_are_redacted(self):
        auth = self.authorization
        auth.authorize(self.token, "c1", Operation.PLAYER_READ)
        for membership in (replace(self.membership, campaign_id="c2"),
                           replace(self.membership, principal_id="other"), None):
            self.directory.memberships["c1", "fixture-player"] = membership
            with self.assertRaises(AccessDenied):
                auth.authorize(self.token, "c1", Operation.PLAYER_READ)

        def broken(_):
            raise OSError("sensitive adapter diagnostic")

        self.directory.session = broken
        with redirect_stderr(io.StringIO()) as stderr, self.assertNoLogs():
            with self.assertRaises(AccessDenied) as failure:
                auth.authorize(self.token, "c1", Operation.PLAYER_READ)
        self.assertTrue(failure.exception.__suppress_context__)
        self.assertNotIn("sensitive", str(failure.exception) + stderr.getvalue())
