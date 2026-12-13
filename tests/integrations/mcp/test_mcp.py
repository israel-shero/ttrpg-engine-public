"""Tests for MCP tool adapter and protocol (MCP-01)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.api import GrantedCheckExecutor, ServiceAPI
from ttrpg_engine.commands import ActionSlot, CommandService
from ttrpg_engine.contracts import Role, Visibility

from ttrpg_engine.integrations.mcp import (
    JsonRpcRequest,
    JsonRpcResponse,
    McpAdapter,
    McpError,
    McpProtocol,
    McpSession,
    McpTool,
    ProtocolError,
    ToolCategory,
    ToolVisibility,
    get_tool,
    list_tools,
)
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.security import CampaignAuthorization, Membership, Session
from ttrpg_engine.storage.sqlite import SQLiteRepository


class TestMcpProtocol(unittest.TestCase):
    def test_parse_request(self) -> None:
        data = '{"jsonrpc":"2.0","method":"test","params":{},"id":1}'
        req = JsonRpcRequest.from_json(data)
        self.assertEqual(req.jsonrpc, "2.0")
        self.assertEqual(req.method, "test")
        self.assertEqual(req.id, 1)

    def test_parse_invalid_json(self) -> None:
        with self.assertRaises(ProtocolError) as cm:
            JsonRpcRequest.from_json("not json")
        self.assertEqual(cm.exception.code, -32700)

    def test_parse_missing_method(self) -> None:
        with self.assertRaises(ProtocolError):
            JsonRpcRequest.from_json('{"jsonrpc":"2.0","params":{}}')

    def test_parse_wrong_version(self) -> None:
        with self.assertRaises(ProtocolError):
            JsonRpcRequest.from_json('{"jsonrpc":"1.0","method":"test"}')

    def test_success_response(self) -> None:
        resp = JsonRpcResponse.success({"result": "ok"}, request_id=1)
        self.assertEqual(resp.result, {"result": "ok"})
        self.assertEqual(resp.id, 1)
        self.assertIsNone(resp.error)

    def test_error_response(self) -> None:
        resp = JsonRpcResponse.make_error(-32600, "invalid request", request_id=1)
        self.assertIsNotNone(resp.error)
        self.assertEqual(resp.error["code"], -32600)

    def test_response_to_json(self) -> None:
        resp = JsonRpcResponse.success("ok", request_id=1)
        data = json.loads(resp.to_json())
        self.assertEqual(data["result"], "ok")
        self.assertEqual(data["id"], 1)

    def test_protocol_handle(self) -> None:
        protocol = McpProtocol()
        protocol.register("test", lambda params: {"echo": params.get("msg")})
        request = '{"jsonrpc":"2.0","method":"test","params":{"msg":"hello"},"id":1}'
        response = protocol.handle(request)
        data = json.loads(response)
        self.assertEqual(data["result"]["echo"], "hello")

    def test_protocol_method_not_found(self) -> None:
        protocol = McpProtocol()
        request = '{"jsonrpc":"2.0","method":"unknown","params":{},"id":1}'
        response = protocol.handle(request)
        data = json.loads(response)
        self.assertEqual(data["error"]["code"], -32601)

    def test_protocol_handler_error(self) -> None:
        protocol = McpProtocol()

        def failing_handler(params):
            raise ProtocolError(-32602, "invalid params")

        protocol.register("fail", failing_handler)
        request = '{"jsonrpc":"2.0","method":"fail","params":{},"id":1}'
        response = protocol.handle(request)
        data = json.loads(response)
        self.assertEqual(data["error"]["code"], -32602)


class TestMcpTools(unittest.TestCase):
    def test_tool_definitions_not_empty(self) -> None:
        tools = list_tools()
        self.assertGreater(len(tools), 0)

    def test_get_tool_by_name(self) -> None:
        tool = get_tool("submit_command")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.name, "submit_command")
        self.assertEqual(tool.category, ToolCategory.COMBAT)

    def test_get_tool_unknown(self) -> None:
        tool = get_tool("unknown_tool")
        self.assertIsNone(tool)

    def test_list_tools_by_visibility(self) -> None:
        public_tools = list_tools(ToolVisibility.PUBLIC)
        self.assertTrue(all(t.visibility == ToolVisibility.PUBLIC for t in public_tools))

    def test_tool_serialization(self) -> None:
        tool = get_tool("list_events")
        self.assertIsNotNone(tool)
        data = tool.to_dict()
        self.assertEqual(data["name"], "list_events")
        self.assertEqual(data["inputSchema"]["required"], ["cursor", "limit"])

    def test_tool_requires_valid_name(self) -> None:
        with self.assertRaises(ValueError):
            McpTool(
                name="invalid name!",
                description="test",
                category=ToolCategory.CHARACTER,
                visibility=ToolVisibility.PUBLIC,
                input_schema={},
                api_method="test",
            )

    def test_unsafe_and_unimplemented_tools_are_unavailable(self) -> None:
        self.assertEqual(list_tools(ToolVisibility.GM_ONLY), ())
        for name in ("roll_dice", "apply_condition", "get_character"):
            self.assertIsNone(get_tool(name))


class Directory:
    def __init__(self) -> None:
        self.sessions: dict[bytes, Session] = {}

    def session(self, digest: bytes) -> Session | None:
        return self.sessions.get(digest)

    def membership(self, campaign_id: str, principal_id: str) -> Membership | None:
        if campaign_id != "synthetic":
            return None
        if principal_id == "gm":
            return Membership(campaign_id, principal_id, Role.TRUSTED_GM)
        return Membership(campaign_id, principal_id, Role.PLAYER, frozenset({"scout"}))


class TestMcpAdapter(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "campaign.sqlite"
        self.repo = SQLiteRepository(self.path)
        with self.repo.transaction() as tx:
            tx.create_campaign("synthetic")
        directory = Directory()
        self.auth = CampaignAuthorization(directory, token_key=b"x" * 32)
        self.player, player = self.auth.issue("owner")
        self.gm, gm = self.auth.issue("gm")
        directory.sessions.update({player.digest: player, gm.digest: gm})
        self.grants = {
            "slot-1": self.grant(1, Visibility.PUBLIC),
            "slot-2": self.grant(2, Visibility.PUBLIC),
            "slot-3": self.grant(3, Visibility.SECRET),
        }
        self.session = McpSession("synthetic", {
            "Authorization": f"Bearer {self.player}", "X-Forwarded-Proto": "https",
        })
        self.adapter = self.make_adapter(self.repo)

    @staticmethod
    def grant(number: int, visibility: Visibility) -> ActionSlot:
        return ActionSlot("synthetic", "scout", "owner", None, f"slot-{number}", f"intent-{number}",
                          number - 1, visibility, dc=15, modifier=0, action_budget=3)

    def make_adapter(self, repo: SQLiteRepository) -> McpAdapter:
        executor = GrantedCheckExecutor(CommandService(repo), lambda command: self.grants.get(command.action_id))
        return McpAdapter(ServiceAPI(auth=self.auth, command_service=executor, repository=repo))

    def command(self, slot_id: str, request_id: str) -> dict:
        slot = self.grants[slot_id]
        return {
            "schema_version": 1, "campaign_id": slot.campaign_id, "request_id": request_id,
            "intent_id": slot.intent_id, "action_id": slot.action_id, "actor_id": slot.actor_id,
            "expected_revision": slot.expected_revision, "target_id": slot.target_id,
            "action": "pf2e.check", "rules_version": PF2E_REMASTER_RULES_VERSION,
            "visibility": slot.visibility.value, "parameters": {},
        }

    def test_durable_retry_recovery_and_independent_identical_actions(self) -> None:
        first = self.command("slot-1", "request-1")
        self.adapter.call_tool(self.session, "submit_command", {"command": first})
        restarted = self.make_adapter(SQLiteRepository(self.path))
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("unexpected RNG")) as rng:
            result = restarted.call_tool(self.session, "submit_command", {"command": first})
            self.assertEqual(result, {"result": {"status": "committed"}})
            status = restarted.call_tool(self.session, "get_action_status", {
                "actor_id": "scout", "action_id": "slot-1",
            })
            self.assertEqual(status["status"], "committed")
            with self.assertRaises(McpError):
                restarted.call_tool(self.session, "submit_command", {
                    "command": self.command("slot-2", "request-1"),
                })
            rng.assert_not_called()
        restarted.call_tool(self.session, "submit_command", {
            "command": self.command("slot-2", "request-2"),
        })
        with self.repo.transaction() as tx:
            events = tx.events("synthetic")
            self.assertEqual([event.payload["action_id"] for event in events], ["slot-1", "slot-2"])
            self.assertNotEqual(events[0].receipt_id, events[1].receipt_id)
            self.assertTrue(all(tx.receipt("synthetic", event.receipt_id) for event in events))

    def test_unauthorized_and_invalid_calls_draw_nothing(self) -> None:
        command = self.command("slot-1", "request-1")
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("unexpected RNG")) as rng:
            for update in ({"actor_id": "other"}, {"campaign_id": "other"}, {"visibility": "secret"},
                           {"parameters": {"modifier": 90}}, {"action_id": "ungranted"}, {"expected_revision": True}):
                with self.subTest(update=update), self.assertRaises(McpError):
                    self.adapter.call_tool(self.session, "submit_command", {"command": command | update})
            untrusted = McpSession("synthetic", {"X-Forwarded-Proto": "https"})
            with self.assertRaises(McpError):
                self.adapter.call_tool(untrusted, "submit_command", {"command": command})
            with self.assertRaises(ProtocolError):
                self.adapter.call_tool(self.session, "list_events", {"cursor": None, "limit": True})
            rng.assert_not_called()
        with self.repo.transaction() as tx:
            self.assertEqual(tx.events("synthetic"), ())

    def test_projection_cursor_and_status_hide_secret_events(self) -> None:
        for number in (1, 2):
            self.adapter.call_tool(self.session, "submit_command", {
                "command": self.command(f"slot-{number}", f"request-{number}"),
            })
        executor = GrantedCheckExecutor(CommandService(self.repo), lambda _: self.grants["slot-3"])
        api = ServiceAPI(auth=self.auth, command_service=executor, repository=self.repo)
        secret = api.submit_command(
            {"Authorization": f"Bearer {self.gm}", "X-Forwarded-Proto": "https"},
            json.dumps({"api_version": "v1", "command": self.command("slot-3", "request-3")}),
        )
        self.assertTrue(secret.ok)
        p1 = self.adapter.call_tool(self.session, "list_events", {"cursor": None, "limit": 1})
        self.assertIsInstance(p1["next_cursor"], str)
        p2 = self.adapter.call_tool(self.session, "list_events", {"cursor": p1["next_cursor"], "limit": 1})
        self.assertIsNone(p2["next_cursor"])
        self.assertEqual(len(p2["items"]), 1)
        with self.assertRaises(McpError) as missing:
            self.adapter.call_tool(self.session, "get_action_status", {"actor_id": "scout", "action_id": "slot-3"})
        self.assertEqual(missing.exception.code, "not_found")

    def test_json_rpc_tool_listing_and_call(self) -> None:
        protocol = self.adapter.protocol(self.session)
        listing = json.loads(protocol.handle('{"jsonrpc":"2.0","method":"tools/list","id":1}'))
        tools = {tool["name"]: tool["inputSchema"] for tool in listing["result"]["tools"]}
        self.assertEqual(tools.keys(), {
            "submit_command", "get_action_status", "list_events", "get_public_receipt",
        })
        self.assertEqual(set(tools["submit_command"]["properties"]["command"]["required"]),
                         self.command("slot-1", "req-1").keys())
        reply = json.loads(protocol.handle(json.dumps({
            "jsonrpc": "2.0", "method": "tools/call", "id": 2,
            "params": {"name": "submit_command", "arguments": {"command": self.command("slot-1", "req-1")}},
        })))
        self.assertEqual(reply["result"]["structuredContent"], {"result": {"status": "committed"}})
