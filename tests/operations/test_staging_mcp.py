"""Exercise staging authentication, MCP and persistence through direct WSGI calls."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from tests.storage.postgres import test_parity
from ttrpg_engine.api.model import MAX_REQUEST_BYTES
from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.commands.grants import DurableCheckGrants
from ttrpg_engine.contracts import Command, ContractError, Role
from ttrpg_engine.integrations.mcp.__main__ import GRANT
from ttrpg_engine.operations.hosted_staging import (
    CHECKPOINT_CAMPAIGN,
    _CHECKPOINT,
    _bootstrap_checkpoint_grants,
    bootstrap,
    create_app,
)
from ttrpg_engine.operations.staging import build_checkpoint_gateway, build_gateway, create_application
from ttrpg_engine.operations.staging_backup import DATABASE, PROJECTION_KEY
from ttrpg_engine.operations.staging_rehearsal import CAMPAIGN as REHEARSAL_CAMPAIGN
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository

HOST = "staging.example.test"
CAMPAIGN = "synthetic-connectivity"
PROTOCOL_VERSION = "2025-11-25"


def rpc(method: str, message_id: int | None = 1, **params: Any) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
    if message_id is not None:
        message["id"] = message_id
    return message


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
        "request_id": "staging-integration-practice-1",
    }


class StagingMcpTests(unittest.TestCase):
    def test_checkpoint_sequence_on_sqlite(self) -> None:
        path = self.data_dir / DATABASE
        repository = SQLiteRepository(path)
        with repository.transaction() as tx:
            tx.create_campaign(CHECKPOINT_CAMPAIGN)
        key = (self.data_dir / PROJECTION_KEY).read_bytes()

        def reopen():
            return build_checkpoint_gateway(
                SQLiteRepository(path), key, gateway_token=self.token, allowed_host=HOST, config=_CHECKPOINT,
            )

        self.exercise_checkpoint_sequence(reopen, lambda: _bootstrap_checkpoint_grants(repository), repository)

    def exercise_checkpoint_sequence(self, reopen, seed, repository) -> None:
        first, second = (command.to_mapping() for command in _CHECKPOINT.reviewed_commands)
        legacy_first = practice_command() | {
            "campaign_id": CHECKPOINT_CAMPAIGN,
            "action_id": "rehearsal-checkpoint-first-check",
            "intent_id": "rehearsal-checkpoint-first-check",
            "request_id": "rehearsal-checkpoint-first-check",
        }
        self.assertEqual(first, legacy_first)
        self.assertEqual(second["expected_revision"], 1)

        seed()
        seed()
        # An exact retry with the CONNECT-15 slot must match the stored grant.
        legacy_slot = replace(
            GRANT, campaign_id=CHECKPOINT_CAMPAIGN, action_id=first["action_id"], intent_id=first["intent_id"],
        )
        issuer = ActorAccess(CHECKPOINT_CAMPAIGN, "operator", Role.TRUSTED_GM)
        DurableCheckGrants(repository).issue(Command.from_mapping(legacy_first), legacy_slot, issuer)
        self.app = reopen()
        item, = self.tool("list_campaigns", cursor=None, limit=10)["structuredContent"]["items"]
        self.assertEqual(item["name"], "Checkpoint Rehearsal")

        def summary():
            return self.tool("get_campaign_summary", campaign_id=item["campaign_id"])["structuredContent"]

        initial = summary()
        opening = initial["opening_checkpoint"]
        self.assertEqual(opening["location"], "Practice Trail")
        self.assertEqual(opening["revision"], 0)
        self.assertEqual(initial["current_revision"], 0)
        self.assertEqual(initial["next_player_command"], first)
        self.assertEqual(initial["party"][0]["hp"], {"current": 12, "maximum": 12})
        rng = "ttrpg_engine.randomness.dice.secrets.randbelow"
        with patch(rng, return_value=10) as draw:
            self.assertTrue(self.tool("submit_command", command=second)["isError"])
            draw.assert_not_called()
            first_result = self.tool("submit_command", command=first)["structuredContent"]
            draw.assert_called_once()

        with repository.transaction() as tx:
            first_grant = tx.action_grant(CHECKPOINT_CAMPAIGN, first["action_id"])
            first_event, = tx.events(CHECKPOINT_CAMPAIGN)
            first_receipt = tx.receipt(CHECKPOINT_CAMPAIGN, first_event.receipt_id)
            self.assertIsNotNone(first_receipt)
        first_id = first_result["result"]["public_receipt_id"]
        first_public_receipt = self.tool("get_public_receipt", receipt_id=first_id)["structuredContent"]

        # The old bootstrap seeded only the first grant. Upgrade this revision-1 database in place.
        self.app = reopen()
        with patch(rng, side_effect=AssertionError("unissued command or replay drew randomness")):
            self.assertEqual(summary()["current_revision"], 1)
            self.assertIsNone(summary()["next_player_command"])
            self.assertTrue(self.tool("submit_command", command=second)["isError"])
            self.assertEqual(self.tool("submit_command", command=first)["structuredContent"], first_result)
            seed()
            seed()
            self.app = reopen()
            resumed = summary()
            self.assertEqual(resumed["current_revision"], 1)
            self.assertEqual(resumed["opening_checkpoint"], opening)
            self.assertEqual(resumed["next_player_command"], second)
            for command in (
                second | {"request_id": "altered-request"},
                second | {"expected_revision": 0},
                second | {"campaign_id": CAMPAIGN},
                first | {"request_id": "altered-first-request"},
                practice_command(),
            ):
                with self.subTest(command=command):
                    self.assertTrue(self.tool("submit_command", command=command)["isError"])

        with patch(rng, return_value=8) as draw:
            second_result = self.tool("submit_command", command=second)["structuredContent"]
            draw.assert_called_once()
        second_id = second_result["result"]["public_receipt_id"]
        self.assertNotEqual(first_id, second_id)
        second_public_receipt = self.tool("get_public_receipt", receipt_id=second_id)["structuredContent"]

        third = second | {
            "action_id": "outside-checkpoint-sequence", "intent_id": "outside-checkpoint-sequence",
            "request_id": "outside-checkpoint-sequence", "expected_revision": 2,
        }
        DurableCheckGrants(repository).issue(Command.from_mapping(third), replace(
            legacy_slot, action_id=third["action_id"], intent_id=third["intent_id"],
            expected_revision=2, action_budget=3,
        ), issuer)
        with patch(rng, side_effect=AssertionError("retry drew randomness")):
            seed()
            self.app = reopen()
            complete = summary()
            self.assertEqual(complete["current_revision"], 2)
            self.assertIsNone(complete["next_player_command"])
            self.assertEqual(complete["opening_checkpoint"], opening)
            self.assertTrue(self.tool("submit_command", command=third)["isError"])
            for command, result, receipt_id, receipt in (
                (first, first_result, first_id, first_public_receipt),
                (second, second_result, second_id, second_public_receipt),
            ):
                self.assertEqual(self.tool("submit_command", command=command)["structuredContent"], result)
                self.assertEqual(self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"], receipt)
        with repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CHECKPOINT_CAMPAIGN), 2)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
            original, followup = tx.events(CHECKPOINT_CAMPAIGN)
            self.assertEqual(original, first_event)
            self.assertEqual(tx.action_grant(CHECKPOINT_CAMPAIGN, first["action_id"]), first_grant)
            self.assertEqual(tx.receipt(CHECKPOINT_CAMPAIGN, original.receipt_id), first_receipt)
            self.assertIsNotNone(tx.receipt(CHECKPOINT_CAMPAIGN, followup.receipt_id))

    def test_reviewed_grant_survives_reopen_before_first_roll(self) -> None:
        def repository():
            return SQLiteRepository(self.data_dir / DATABASE)

        def gateway():
            return build_gateway(
                repository(), (self.data_dir / PROJECTION_KEY).read_bytes(),
                gateway_token=self.token, allowed_host=HOST, campaign_discovery=True,
            )

        self.app = gateway()
        slot = replace(GRANT, action_id="reviewed-check", intent_id="reviewed-intent")
        wire = practice_command() | {
            "action_id": slot.action_id, "intent_id": slot.intent_id, "request_id": "reviewed-request",
        }
        command = Command.from_mapping(wire)
        issuer = ActorAccess(CAMPAIGN, "operator", Role.TRUSTED_GM)
        store = DurableCheckGrants(repository())
        rng = "ttrpg_engine.randomness.dice.secrets.randbelow"
        with patch(rng, side_effect=AssertionError("unexpected roll")):
            self.assertTrue(self.tool("submit_command", command=wire)["isError"])
            with self.assertRaises(ContractError):
                store.issue(command, slot, ActorAccess(CAMPAIGN, GRANT.owner_id, Role.PLAYER))
            store.issue(command, slot, issuer)
            store.issue(command, slot, issuer)
            with self.assertRaises(ContractError):
                store.issue(command, replace(slot, dc=slot.dc + 1), issuer)
            self.app = gateway()
            self.assertTrue(self.tool("submit_command", command=wire | {"request_id": "changed"})["isError"])
        with patch(rng, return_value=11) as draw:
            outcome = self.tool("submit_command", command=wire)["structuredContent"]
            draw.assert_called_once()
        receipt_id = outcome["result"]["public_receipt_id"]
        receipt = self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"]
        self.app = gateway()
        with patch(rng, side_effect=AssertionError("retry rolled")):
            self.assertEqual(self.tool("submit_command", command=wire)["structuredContent"], outcome)
            self.assertEqual(self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"], receipt)
        with repository().transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
            self.assertEqual(len(tx.events(CAMPAIGN)), 1)

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name) / "fixture"
        self.token = secrets.token_urlsafe(32)
        self.app = self.reopen()

    def reopen(self):
        return create_application(
            self.data_dir, gateway_token=self.token, allowed_host=HOST,
        )

    def test_opt_in_campaign_discovery_preserves_the_write_fixture(self) -> None:
        repository = SQLiteRepository(self.data_dir / DATABASE)
        key = (self.data_dir / PROJECTION_KEY).read_bytes()
        operator = secrets.token_urlsafe(32)
        with repository.transaction() as transaction:
            transaction.create_campaign(REHEARSAL_CAMPAIGN)

        def open_discovery(*, operator_token=None):
            return build_gateway(repository, key, gateway_token=self.token,
                                 allowed_host=HOST, campaign_discovery=True,
                                 rehearsal_operator_token=operator_token)

        self.app = open_discovery()
        discovery = rpc("tools/list")
        self.assertEqual(self.request("POST", "/mcp", discovery, authenticated=False)[0], 401)
        names = {tool["name"] for tool in self.rpc(discovery)["result"]["tools"]}
        self.assertEqual(names, {"list_campaigns", "get_campaign_summary", "list_events",
                                 "get_public_receipt", "get_action_status", "submit_command"})
        first = self.tool("list_campaigns", cursor=None, limit=1)["structuredContent"]
        self.assertIsNotNone(first["next_cursor"])
        self.app = open_discovery()
        second = self.tool("list_campaigns", cursor=first["next_cursor"], limit=1)["structuredContent"]
        self.assertEqual(self.tool("list_campaigns", cursor=None, limit=1)["structuredContent"], first)
        self.assertIsNone(second["next_cursor"])
        by_name = {item["name"]: item for item in first["items"] + second["items"]}
        self.assertEqual(set(by_name), {"Practice Expedition", "Practice Voyage"})
        self.assertEqual(by_name["Practice Voyage"]["ruleset"]["id"], "synthetic-other")
        campaign_ref = by_name["Practice Expedition"]["campaign_id"]
        summary = self.tool("get_campaign_summary", campaign_id=campaign_ref)["structuredContent"]
        self.assertEqual([actor["name"] for actor in summary["party"]], ["Practice Scout", "Practice Guide"])
        self.assertEqual(summary["party"][0]["hp"], {"current": 8, "maximum": 12})
        self.assertIsNone(summary["party"][1]["hp"])
        self.assertEqual(summary["opening_checkpoint"]["source_checkpoint"], "trailhead-opening")
        self.assertNotIn("current_revision", summary)
        voyage = self.tool("get_campaign_summary", campaign_id=by_name["Practice Voyage"]["campaign_id"])
        self.assertNotIn("opening_checkpoint", voyage["structuredContent"])
        self.assertTrue(self.tool("get_campaign_summary", campaign_id="a" * 64)["isError"])
        self.assertEqual(self.events(), [])
        with repository.transaction() as transaction:
            self.assertEqual(transaction.campaign_revision(CAMPAIGN), 0)
        command = practice_command()
        committed = self.tool("submit_command", command=command)["structuredContent"]["result"]
        self.assertEqual(committed["status"], "committed")
        self.assertEqual(committed["public_receipt_id"], self.events()[0]["receipt"])
        with repository.transaction() as transaction:
            event, = transaction.events(CAMPAIGN)
        self.assertIsNone(summary["latest_narrative_update"])
        self.assertIsNone(summary["next_player_command"])
        self.app = open_discovery(operator_token=operator)
        packet = rpc("tools/call", name="record_expedition_narration",
                     arguments={"text": "The scout marks the trail."})
        self.assertIn("error", self.rpc(packet))
        _, _, written = self.request("POST", "/mcp", packet, HTTP_AUTHORIZATION=f"Bearer {operator}")
        self.assertEqual(written["result"]["structuredContent"], {"status": "committed", "revision": 2})
        self.app = open_discovery(operator_token=operator)
        _, _, retried = self.request("POST", "/mcp", packet, HTTP_AUTHORIZATION=f"Bearer {operator}")
        self.assertEqual(retried, written)
        resumed = self.tool("get_campaign_summary", campaign_id=campaign_ref)["structuredContent"]
        self.assertEqual(resumed["latest_narrative_update"], {"text": "The scout marks the trail."})
        self.assertNotIn(event.receipt_id, json.dumps(resumed))
        next_command = resumed["next_player_command"]
        self.assertEqual(next_command["expected_revision"], 2)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("unexpected roll")):
            self.assertTrue(self.tool("submit_command", command=next_command | {"request_id": "other"})["isError"])
            self.assertTrue(self.tool("submit_command", command=next_command | {"campaign_id": "other"})["isError"])
        outcome = self.tool("submit_command", command=next_command)["structuredContent"]
        self.assertEqual(outcome["result"]["status"], "committed")
        public_history = self.events()
        self.assertEqual(len(public_history), 2)
        self.assertNotEqual(public_history[0]["receipt"], public_history[1]["receipt"])
        receipt_id = outcome["result"]["public_receipt_id"]
        self.assertEqual(receipt_id, public_history[1]["receipt"])
        receipt = self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"]
        self.assertIn(receipt["degree"], {"critical_failure", "failure", "success", "critical_success"})
        self.app = open_discovery(operator_token=operator)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("retry rolled")):
            self.assertEqual(self.tool("submit_command", command=next_command)["structuredContent"], outcome)
        self.assertEqual(self.events(), public_history)
        self.assertEqual(self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"], receipt)
        finished = self.tool("get_campaign_summary", campaign_id=campaign_ref)["structuredContent"]
        self.assertIsNone(finished["next_player_command"])
        self.assertEqual(finished["latest_narrative_update"], resumed["latest_narrative_update"])
        issue = rpc("tools/call", name="issue_expedition_reviewed_check", arguments={})
        self.assertIn("error", self.rpc(issue))
        _, _, issued = self.request("POST", "/mcp", issue, HTTP_AUTHORIZATION=f"Bearer {operator}")
        self.assertEqual(issued["result"]["structuredContent"], {"status": "issued", "expected_revision": 3})
        with repository.transaction() as transaction:
            self.assertEqual(transaction.campaign_revision(CAMPAIGN), 3)
        self.app = open_discovery(operator_token=operator)
        reviewed = self.tool("get_campaign_summary", campaign_id=campaign_ref)["structuredContent"]
        self.assertEqual(reviewed["next_player_command"]["expected_revision"], 3)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", return_value=11) as draw:
            committed = self.tool("submit_command", command=reviewed["next_player_command"])["structuredContent"]
            draw.assert_called_once()
        self.app = open_discovery(operator_token=operator)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("retry rolled")):
            self.assertEqual(self.tool("submit_command", command=reviewed["next_player_command"])["structuredContent"],
                             committed)
        self.assertEqual(committed["result"]["public_receipt_id"], self.events()[-1]["receipt"])
        with repository.transaction() as transaction:
            self.assertEqual(transaction.campaign_revision(CAMPAIGN), 4)

    def test_rehearsal_uses_separate_roles_and_replays_after_reopen(self) -> None:
        operator = secrets.token_urlsafe(32)
        key = (self.data_dir / PROJECTION_KEY).read_bytes()

        def open_rehearsal():
            return build_gateway(
                SQLiteRepository(self.data_dir / DATABASE), key,
                gateway_token=self.token, allowed_host=HOST, rehearsal_operator_token=operator,
            )

        with self.assertRaisesRegex(ValueError, "separate operator token"):
            build_gateway(SQLiteRepository(self.data_dir / DATABASE), key,
                          gateway_token=self.token, allowed_host=HOST, rehearsal_operator_token=self.token)
        repository = SQLiteRepository(self.data_dir / DATABASE)
        with repository.transaction() as tx:
            tx.create_campaign(REHEARSAL_CAMPAIGN)
        self.exercise_rehearsal(repository, open_rehearsal, operator)

    def exercise_rehearsal(self, repository, open_rehearsal, operator: str) -> None:
        self.app = open_rehearsal()

        def step(name, revision, *, gm=False):
            packet = rpc("tools/call", name="advance_rehearsal",
                         arguments={"step": name, "expected_revision": revision})
            options = {"HTTP_AUTHORIZATION": f"Bearer {operator}"} if gm else {}
            status, _, reply = self.request("POST", "/mcp", packet, **options)
            self.assertEqual(status, 200)
            self.assertNotIn("error", reply)
            return reply["result"]

        initial = self.tool("get_rehearsal_state")["structuredContent"]
        _, _, operator_tools = self.request("POST", "/mcp", rpc("tools/list"),
                                            HTTP_AUTHORIZATION=f"Bearer {operator}")
        self.assertEqual({item["name"] for item in operator_tools["result"]["tools"]},
                         {"get_rehearsal_state", "advance_rehearsal"})
        self.assertEqual(initial["revision"], 0)
        self.assertEqual(initial["next_step"], "explore")
        self.assertEqual(step("start", 1)["structuredContent"]["error"]["code"], "access_denied")
        self.assertEqual(step("strike", 2, gm=True)["structuredContent"]["error"]["code"], "access_denied")
        self.assertEqual(step("strike", 2)["structuredContent"]["error"]["code"], "stale_revision")
        self.assertEqual(step("explore", 1)["structuredContent"]["error"]["code"], "stale_revision")
        self.assertEqual(self.tool("get_rehearsal_state")["structuredContent"], initial)
        self.assertEqual(step("explore", 0)["structuredContent"]["revision"], 1)
        self.assertEqual(step("start", 1, gm=True)["structuredContent"]["revision"], 2)
        barrier = Barrier(2, timeout=5)

        def concurrent_strike(_):
            barrier.wait()
            return step("strike", 2)["structuredContent"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(concurrent_strike, range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["revision"], 3)
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("clock draw")):
            finished = step("recover", 3, gm=True)["structuredContent"]
        self.assertEqual(finished["completed"], ["explore", "start", "strike", "recover"])
        self.assertEqual(finished["clock_tick"], 10)
        self.assertEqual([entry["step"] for entry in finished["receipts"]], finished["completed"])
        self.assertIn(finished["receipts"][2]["degree"],
                      {"critical_failure", "failure", "success", "critical_success"})
        self.assertEqual(len({entry["id"] for entry in finished["receipts"]}), 4)
        self.assertTrue(all(set(entry) <= {"id", "step", "revision", "degree"} for entry in finished["receipts"][:-1]))
        self.assertEqual(finished["receipts"][-1]["kind"], "event")
        self.assertIsNone(finished["next_step"])
        self.app = open_rehearsal()
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=AssertionError("reroll")):
            for index, name in enumerate(finished["completed"]):
                self.assertEqual(step(name, index, gm=name in {"start", "recover"})["structuredContent"], finished)
        with repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(REHEARSAL_CAMPAIGN), 4)
            public_ids = {entry["id"] for entry in finished["receipts"]}
            *random_events, recovery = tx.events(REHEARSAL_CAMPAIGN)
            self.assertIsNone(recovery.receipt_id)
            self.assertNotIn(recovery.event_id, public_ids)
            for event in random_events:
                self.assertIsNotNone(event.receipt_id)
                self.assertNotIn(event.receipt_id, public_ids)
                self.assertIsNotNone(tx.receipt(REHEARSAL_CAMPAIGN, event.receipt_id))
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
        self.assertEqual(self.events(), [])



    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | bytes | None = None,
        *,
        authenticated: bool = True,
        **overrides: Any,
    ) -> tuple[int, dict[str, str], Any]:
        payload = json.dumps(body).encode() if isinstance(body, dict) else body or b""
        environment: dict[str, Any] = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "HTTP_HOST": HOST,
            "wsgi.url_scheme": "https",
            "wsgi.input": BytesIO(payload),
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(payload)),
        }
        if authenticated:
            environment["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        environment.update(overrides)
        setup_testing_defaults(environment)
        status: list[int] = []
        headers: dict[str, str] = {}

        def start_response(line, response_headers, exc_info=None):
            status.append(int(line.split()[0]))
            headers.update((name.lower(), value) for name, value in response_headers)

        response = self.app(environment, start_response)
        try:
            reply = b"".join(response)
        finally:
            if hasattr(response, "close"):
                response.close()
        self.assertEqual(len(status), 1)
        return status[0], headers, json.loads(reply) if reply else None

    def rpc(self, message: dict[str, Any]) -> dict[str, Any]:
        status, headers, reply = self.request("POST", "/mcp", message)
        self.assertEqual(status, 200, reply)
        self.assertIn("application/json", headers["content-type"])
        self.assertEqual(reply["jsonrpc"], "2.0")
        self.assertEqual(reply["id"], message["id"])
        return reply

    def tool(self, name: str, **arguments: Any) -> dict[str, Any]:
        return self.rpc(rpc("tools/call", name=name, arguments=arguments))["result"]

    def events(self) -> list[dict[str, Any]]:
        return self.tool("list_events", cursor=None, limit=10)["structuredContent"]["items"]

    def test_gateway_authentication_and_transport_boundary(self) -> None:
        message = rpc("tools/call", name="submit_command", arguments={"command": practice_command()})

        for auth in (None, "Basic garbage", f"Bearer {secrets.token_urlsafe(32)}"):
            with self.subTest(header_present=auth is not None):
                overrides = {"HTTP_AUTHORIZATION": auth} if auth is not None else {}
                status, _, _ = self.request(
                    "POST", "/mcp", message, authenticated=False, **overrides,
                )
                self.assertEqual(status, 401)

        for overrides in (
            {"HTTP_HOST": f"{HOST}.invalid"},
            {"HTTP_ORIGIN": f"https://{HOST}"},
            {"HTTP_ORIGIN": "null"},
            {"wsgi.url_scheme": "http", "HTTP_X_FORWARDED_PROTO": "https"},
        ):
            with self.subTest(overrides=overrides):
                status, _, _ = self.request("POST", "/mcp", message, **overrides)
                self.assertEqual(status, 403)

        status, headers, _ = self.request("GET", "/mcp")
        self.assertEqual(status, 405)
        self.assertIn("POST", headers["allow"])

        for path in ("/health", "/ready"):
            with self.subTest(path=path):
                status, _, reply = self.request("GET", path, authenticated=False)
                self.assertEqual(status, 200)
                self.assertEqual(reply, {"status": "ok"})

        with patch.object(SQLiteRepository, "transaction", side_effect=RuntimeError("diagnostic must stay private")):
            status, _, reply = self.request("GET", "/ready", authenticated=False)
        self.assertEqual(status, 503)
        self.assertEqual(reply, {"status": "unready"})
        self.assertEqual(self.events(), [])

    def test_http_rehearsal_is_restricted_to_loopback(self) -> None:
        with self.assertRaises(ValueError):
            create_application(
                self.data_dir, gateway_token=self.token, allowed_host=HOST, require_https=False,
            )

        address = "127.0.0.1:8080"
        self.app = create_application(
            self.data_dir, gateway_token=self.token, allowed_host=address, require_https=False,
        )
        for remote, code in (("192.0.2.1", 403), ("127.0.0.1", 200)):
            with self.subTest(remote=remote):
                status, _, _ = self.request(
                    "GET", "/health", authenticated=False,
                    HTTP_HOST=address, REMOTE_ADDR=remote, **{"wsgi.url_scheme": "http"},
                )
                self.assertEqual(status, code)

    def test_existing_nonfixture_database_is_rejected_before_bootstrap(self) -> None:
        directory = self.data_dir.parent / "other"
        directory.mkdir()
        repository = SQLiteRepository(directory / "connectivity.sqlite3")
        with repository.transaction() as transaction:
            transaction.create_campaign("other-test-campaign")
        with self.assertRaisesRegex(ValueError, "exactly the synthetic connectivity campaign"):
            create_application(directory, gateway_token=self.token, allowed_host=HOST)
        self.assertFalse((directory / "public-ids.key").exists())

    def test_malformed_and_oversized_requests_leave_no_state(self) -> None:
        command = rpc("tools/call", name="submit_command", arguments={"command": practice_command()})
        for body, overrides, status_expected in (
            (command, {"CONTENT_TYPE": "text/plain"}, 415),
            (command, {"CONTENT_LENGTH": "-1"}, 400),
            (command, {"CONTENT_LENGTH": "bogus"}, 400),
            (b"x", {"CONTENT_LENGTH": "2"}, 400),
            (command, {"CONTENT_LENGTH": str(MAX_REQUEST_BYTES + 1)}, 413),
            (command, {"HTTP_TRANSFER_ENCODING": "chunked"}, 400),
            (command, {"HTTP_MCP_PROTOCOL_VERSION": "unsupported"}, 400),
        ):
            with self.subTest(overrides=overrides):
                status, _, _ = self.request("POST", "/mcp", body, **overrides)
                self.assertEqual(status, status_expected)

        for body in (b"{", b"\xff"):
            with self.subTest(body=body):
                status, _, reply = self.request("POST", "/mcp", body)
                self.assertEqual(status, 200)
                self.assertEqual(reply["error"]["code"], -32700)
                self.assertIsNone(reply.get("id"))

        notice = rpc("tools/call", None, name="submit_command", arguments={"command": practice_command()})
        status, _, reply = self.request("POST", "/mcp", notice)
        self.assertEqual((status, reply), (202, None))
        self.assertEqual(self.events(), [])

    def test_discovery_and_public_receipt_survive_application_restart(self) -> None:
        initialization = self.rpc(rpc(
            "initialize", protocolVersion=PROTOCOL_VERSION, capabilities={},
            clientInfo={"name": "staging-wsgi-tests", "version": "1.0.0"},
        ))["result"]
        self.assertEqual(initialization["protocolVersion"], PROTOCOL_VERSION)
        self.assertIn("tools", initialization["capabilities"])
        status, _, reply = self.request("POST", "/mcp", rpc("notifications/initialized", None))
        self.assertEqual((status, reply), (202, None))

        tools = self.rpc(rpc("tools/list"))["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {
            "submit_command", "get_action_status", "list_events", "get_public_receipt",
        })
        self.assertEqual(self.events(), [])

        command = practice_command()
        invalid = self.tool("submit_command", command=command | {"visibility": "secret"})
        self.assertTrue(invalid["isError"])
        self.assertEqual(self.events(), [])

        result = self.tool("submit_command", command=command)["structuredContent"]
        self.assertEqual(result, {"result": {"status": "committed"}})
        event, = self.events()
        self.assertEqual(set(event), {"id", "kind", "receipt"})
        receipt_id = event["receipt"]
        self.assertEqual(len(receipt_id), 64)

        repository = SQLiteRepository(self.data_dir / "connectivity.sqlite3")
        with repository.transaction() as tx:
            committed, = tx.events(CAMPAIGN)
            self.assertNotEqual(receipt_id, committed.receipt_id)
            stored_receipt = tx.receipt(CAMPAIGN, committed.receipt_id)
            self.assertIsNotNone(stored_receipt)
            degree = stored_receipt["check"]["final_degree"]
        self.app = self.reopen()
        public_receipt = self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"]
        self.assertEqual(public_receipt, {"id": receipt_id, "status": "recorded", "degree": degree})
        self.assertTrue(self.tool("get_public_receipt", receipt_id=committed.receipt_id)["isError"])
        self.assertEqual(self.tool("submit_command", command=command)["structuredContent"], result)
        self.assertEqual(self.events(), [event])
        self.assertEqual(self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"], public_receipt)

        with repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
            self.assertEqual(tx.events(CAMPAIGN), (committed,))


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "disposable PostgreSQL DSN not configured")
class PostgresGatewayTests(test_parity.DisposablePostgres, unittest.TestCase):
    def test_hosted_factory_checkpoint_sequence(self) -> None:
        self.setup_postgres()
        client = StagingMcpTests()
        client.token = secrets.token_urlsafe(32)
        env = {
            "TTRPG_STAGING_CHECKPOINT_SESSION": "1",
            "TTRPG_STAGING_GATEWAY_TOKEN": client.token,
            "TTRPG_STAGING_HOST": HOST,
            "TTRPG_STAGING_PUBLIC_ID_KEY": secrets.token_hex(32),
        }
        with (patch.dict(os.environ, env),
              patch("ttrpg_engine.operations.hosted_staging._settings", return_value=(self.connect, self.schema))):
            client.exercise_checkpoint_sequence(
                create_app, lambda: bootstrap(self.connect, self.schema, checkpoint_session=True), self.repository,
            )

