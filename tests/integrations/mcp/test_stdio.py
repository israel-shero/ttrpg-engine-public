"""Exercise the real local MCP server across independent Python processes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from ttrpg_engine.api.model import MAX_REQUEST_BYTES
from ttrpg_engine.integrations.mcp.__main__ import main
from ttrpg_engine.integrations.mcp.stdio import serve_stdio
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository

REPO = Path(__file__).resolve().parents[3]
CAMPAIGN = "synthetic-connectivity"
VERSION = "2025-11-25"


def request(method: str, message_id: int | None = None, **params: Any) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
    if message_id is not None:
        message["id"] = message_id
    return message


def tool(name: str, message_id: int | None = None, **arguments: Any) -> dict[str, Any]:
    return request("tools/call", message_id, name=name, arguments=arguments)


def initialize() -> dict[str, Any]:
    return request(
        "initialize", 1, protocolVersion=VERSION, capabilities={},
        clientInfo={"name": "stdio-integration-test", "version": "1.0.0"},
    )


def practice_command() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "campaign_id": CAMPAIGN,
        "actor_id": "practice-scout",
        "action_id": "practice-check-1",
        "intent_id": "practice-intent-1",
        "expected_revision": 0,
        "rules_version": PF2E_REMASTER_RULES_VERSION,
        "action": "pf2e.check",
        "target_id": None,
        "visibility": "public",
        "parameters": {},
        "request_id": "stdio-test-request-1",
    }


class StdioIntegrationTests(unittest.TestCase):
    def run_server(
        self, directory: str, *messages: dict[str, Any] | str,
    ) -> list[dict[str, Any]]:
        transcript = "".join(
            (message if isinstance(message, str) else json.dumps(message)) + "\n"
            for message in messages
        )
        result = subprocess.run(
            [sys.executable, "-B", "-m", "ttrpg_engine.integrations.mcp"],
            cwd=REPO,
            env={**os.environ, "TTRPG_MCP_DATA_DIR": directory},
            input=transcript,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertTrue(all(reply.get("jsonrpc") == "2.0" for reply in replies), replies)
        return replies

    def test_practice_check_and_opaque_receipt_survive_process_restart(self) -> None:
        command = practice_command()
        with tempfile.TemporaryDirectory() as directory:
            replies = self.run_server(
                directory, initialize(), request("notifications/initialized"),
                request("tools/list", 2),
                tool("submit_command", 3, command=command | {"parameters": {"die": 20}}),
                tool("submit_command", command=command),
                tool("list_events", 4, cursor=None, limit=10),
                tool("submit_command", 5, command=command),
                tool("list_events", 6, cursor=None, limit=10),
            )
            self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4, 5, 6])
            self.assertEqual(replies[0]["result"]["protocolVersion"], VERSION)
            self.assertIn("tools", replies[0]["result"]["capabilities"])
            tools = {item["name"] for item in replies[1]["result"]["tools"]}
            self.assertEqual(tools, {
                "submit_command", "get_action_status", "list_events", "get_public_receipt",
            })
            self.assertTrue(replies[2]["result"]["isError"])
            self.assertEqual(replies[3]["result"]["structuredContent"]["items"], [])
            committed = replies[4]["result"]["structuredContent"]
            self.assertEqual(committed, {"result": {"status": "committed"}})
            events = replies[5]["result"]["structuredContent"]["items"]
            self.assertEqual(len(events), 1)
            opaque_receipt = events[0]["receipt"]

            reopened = self.run_server(
                directory, initialize(), request("notifications/initialized"),
                tool("get_public_receipt", 2, receipt_id=opaque_receipt),
                tool("submit_command", 3, command=command),
                tool("list_events", 4, cursor=None, limit=10),
            )
            self.assertEqual([reply["id"] for reply in reopened], [1, 2, 3, 4])
            receipt = reopened[1]["result"]["structuredContent"]
            self.assertIn(receipt.pop("degree"), {"critical_failure", "failure", "success", "critical_success"})
            self.assertEqual(receipt, {"id": opaque_receipt, "status": "recorded"})
            self.assertEqual(reopened[2]["result"]["structuredContent"], committed)
            self.assertEqual(reopened[3]["result"]["structuredContent"]["items"], events)

            repository = SQLiteRepository(Path(directory) / "connectivity.sqlite3")
            with repository.transaction() as tx:
                self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
                stored, = tx.events(CAMPAIGN)
                self.assertIsNotNone(stored.receipt_id)
                self.assertNotEqual(opaque_receipt, stored.receipt_id)
                receipt = tx.receipt(CAMPAIGN, stored.receipt_id)
                self.assertIsNotNone(receipt)
                self.assertIn(receipt["check"]["selected_die"], range(1, 21))
                self.assertEqual(len(receipt["check"]["raw_draws"]), 1)

    def test_malformed_input_and_preinitialize_submission_leave_no_events(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"PYTHONINTMAXSTRDIGITS": "640"}),
        ):
            replies = self.run_server(
                directory, "{", "9" * 1_000, tool("submit_command", 9, command=practice_command()),
                initialize(), request("notifications/initialized"),
                tool("list_events", 2, cursor=None, limit=10),
            )
        self.assertEqual([reply.get("id") for reply in replies], [None, None, 9, 1, 2])
        self.assertEqual([reply["error"]["code"] for reply in replies[:2]], [-32700, -32700])
        self.assertIn("error", replies[2])
        self.assertEqual(replies[4]["result"]["structuredContent"]["items"], [])

    def test_old_protocol_selects_supported_version_and_ignores_premature_notification(self) -> None:
        older = initialize()
        older["params"]["protocolVersion"] = "2024-11-05"
        messages = (
            request("notifications/initialized"), older, request("tools/list", 2),
            request("initialize", 3, protocolVersion=VERSION), request("ping", 4),
        )
        output = BytesIO()
        transcript = b"\xff\n" + b"".join(
            (json.dumps(message) + "\n").encode("utf-8") for message in messages
        )
        bind = Mock()
        serve_stdio(BytesIO(transcript), output, bind)
        malformed, negotiated, early, duplicate, ping = [
            json.loads(line) for line in output.getvalue().splitlines()
        ]
        self.assertEqual(malformed["error"]["code"], -32700)
        self.assertEqual(negotiated["result"]["protocolVersion"], VERSION)
        self.assertEqual(early["error"]["code"], -32600)
        self.assertEqual(duplicate["error"]["code"], -32602)
        self.assertEqual(ping["result"], {})
        bind.assert_not_called()

    def test_oversized_frame_does_not_consume_trailing_requests(self) -> None:
        output = BytesIO()
        oversized = b"x" * (MAX_REQUEST_BYTES + 1)
        source = BytesIO(oversized + b"\n" + json.dumps(initialize()).encode("utf-8") + b"\n")
        bind = Mock()
        serve_stdio(source, output, bind)
        error, = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(error["error"]["code"], -32600)
        self.assertEqual(source.tell(), len(oversized))
        bind.assert_not_called()

    def test_startup_rejects_a_file_as_fixture_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            unusable = Path(directory) / "file"
            unusable.touch()
            with (
                patch.dict(os.environ, {"TTRPG_MCP_DATA_DIR": str(unusable)}),
                patch.object(sys, "argv", ["mcp"]),
                patch.object(sys, "stdout", new_callable=StringIO) as stdout,
                patch.object(sys, "stderr", new_callable=StringIO) as stderr,
            ):
                self.assertEqual(main(), 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "Could not start the synthetic MCP fixture\n")
