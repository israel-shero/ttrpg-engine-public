import json
import unittest
from unittest.mock import Mock

from ttrpg_engine.api import ServiceAPI
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.integrations.mcp.adapter import McpAdapter, McpSession
from ttrpg_engine.integrations.mcp.protocol import JsonRpcRequest
from ttrpg_engine.projections.campaigns import CampaignLabel, PartyMember
from ttrpg_engine.security import CampaignAuthorization, Membership


class Directory:
    def __init__(self):
        self.sessions = {}
        self.memberships = {
            (campaign, player): Membership(campaign, player, Role.PLAYER)
            for campaign, player in (("internal-a", "player-one"), ("internal-b", "player-one"),
                                     ("internal-c", "player-two"))
        }

    def session(self, digest):
        return self.sessions.get(digest)

    def membership(self, campaign_id, principal_id):
        return self.memberships.get((campaign_id, principal_id))


class Index:
    def campaign_ids(self, principal_id):
        if principal_id == "player-one":
            return ("internal-a", "internal-b", "internal-b", "internal-c")
        if principal_id == "player-two":
            return ("internal-c",)
        return ()

    def label(self, campaign_id):
        return CampaignLabel({"internal-a": "Practice Expedition", "internal-b": "Practice Voyage",
                              "internal-c": "Private Practice"}[campaign_id], "pf2e", "remaster-1")

    def party(self, campaign_id):
        if campaign_id == "internal-c":
            return ()
        return (
            PartyMember("internal-scout", "Scout", Visibility.PUBLIC, (0, 12), Visibility.PUBLIC),
            PartyMember("internal-ally", "Guide", Visibility.PUBLIC, (17, 18), Visibility.SECRET),
            PartyMember("hidden-actor", "GM-ONLY-SENTINEL", Visibility.SECRET, (91, 95), Visibility.PUBLIC),
        )


class CampaignDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Directory()
        self.index = Index()
        self.repo = Mock()
        self.commands = Mock()
        self.auth = CampaignAuthorization(self.directory, token_key=b"a" * 32)
        self.one = self.headers("player-one")
        self.two = self.headers("player-two")
        self.service = self.reopen()

    def headers(self, principal):
        token, session = self.auth.issue(principal)
        self.directory.sessions[session.digest] = session
        return {"Authorization": f"Bearer {token}", "X-Forwarded-Proto": "https"}

    def reopen(self):
        return ServiceAPI(auth=self.auth, repository=self.repo, command_service=self.commands,
                          public_id_key=b"p" * 32, campaign_index=self.index)

    def test_pagination_and_references_survive_restart_and_exclude_other_memberships(self):
        page = self.service.list_campaigns(self.one, cursor=None, limit=1).data
        self.assertIsNotNone(page["next_cursor"])
        reopened = self.reopen()
        self.assertEqual(page, reopened.list_campaigns(self.one, cursor=None, limit=1).data)
        second = reopened.list_campaigns(self.one, cursor=page["next_cursor"], limit=1).data
        self.assertIsNone(second["next_cursor"])
        items = page["items"] + second["items"]
        self.assertEqual({item["name"] for item in items}, {"Practice Expedition", "Practice Voyage"})
        self.assertEqual(len({item["campaign_id"] for item in items}), 2)
        self.assertEqual(reopened.list_campaigns(self.two, cursor=page["next_cursor"], limit=1).status_code, 400)
        self.assertEqual(reopened.list_campaigns(self.one, cursor="bad", limit=1).status_code, 400)
        self.assertEqual(reopened.list_campaigns(self.one, cursor=None, limit=True).status_code, 400)
        empty = reopened.list_campaigns(self.headers("player-with-no-campaigns"), cursor=None, limit=10)
        self.assertEqual(empty.data, {"items": [], "next_cursor": None})

    def test_summary_excludes_private_fields_and_revoked_objects_without_writes(self):
        page = self.service.list_campaigns(self.one, cursor=None, limit=1).data
        item, = page["items"]
        public_id = item["campaign_id"]
        response = self.service.get_campaign_summary(self.one, campaign_id=public_id)
        self.assertTrue(response.ok)
        self.assertEqual(set(response.data), {"schema_version", "campaign_id", "name", "ruleset", "party"})
        self.assertEqual(response.data["schema_version"], 1)
        self.assertEqual(response.data["party"][0]["hp"], {"current": 0, "maximum": 12})
        self.assertIsNone(response.data["party"][1]["hp"])
        serialized = json.dumps(dict(response.data))
        for private in ("GM-ONLY-SENTINEL", "internal-", "hidden-actor", '"current": 17'):
            self.assertNotIn(private, serialized)
        self.assertEqual(len(response.data["party"]), 2)
        self.assertEqual(self.reopen().get_campaign_summary(self.one, campaign_id=public_id).data, response.data)
        unknown = self.service.get_campaign_summary(self.two, campaign_id="b" * 64)
        self.assertEqual(self.service.get_campaign_summary(self.two, campaign_id=public_id), unknown)
        self.assertEqual(self.service.get_campaign_summary({}, campaign_id=public_id), unknown)
        revoke = "internal-a" if item["name"] == "Practice Expedition" else "internal-b"
        del self.directory.memberships[(revoke, "player-one")]
        self.assertEqual(self.service.get_campaign_summary(self.one, campaign_id=public_id), unknown)
        self.assertEqual(self.service.list_campaigns(self.one, cursor=page["next_cursor"], limit=1).status_code, 400)
        self.assertEqual(len(self.service.list_campaigns(self.one, cursor=None, limit=20).data["items"]), 1)
        self.assertEqual(self.repo.mock_calls, [])
        self.assertEqual(self.commands.mock_calls, [])

    def test_mcp_protocol_exposes_authenticated_reads_only_when_configured(self):
        def call(protocol, method, params):
            return protocol.dispatch(JsonRpcRequest("2.0", method, params, 1)).to_dict()["result"]

        session = McpSession("internal-c", self.one)
        enabled = McpAdapter(self.service).protocol(session)
        self.assertEqual({item["name"] for item in call(enabled, "tools/list", {})["tools"]} &
                         {"list_campaigns", "get_campaign_summary"}, {"list_campaigns", "get_campaign_summary"})
        page = call(enabled, "tools/call", {
            "name": "list_campaigns", "arguments": {"cursor": None, "limit": 20},
        })["structuredContent"]
        self.assertEqual(len(page["items"]), 2)
        campaign_id = page["items"][0]["campaign_id"]
        result = call(enabled, "tools/call", {
            "name": "get_campaign_summary", "arguments": {"campaign_id": campaign_id},
        })["structuredContent"]
        self.assertEqual(result["campaign_id"], campaign_id)
        unauthenticated = McpAdapter(self.service).protocol(McpSession("internal-a", {}))
        denied = call(unauthenticated, "tools/call", {
            "name": "get_campaign_summary", "arguments": {"campaign_id": campaign_id},
        })
        self.assertTrue(denied["isError"])
        self.assertEqual(denied["structuredContent"]["error"]["code"], "access_denied")
        legacy = ServiceAPI(auth=self.auth, repository=self.repo, command_service=self.commands)
        self.assertEqual(len(McpAdapter(legacy).list_available_tools()), 4)
