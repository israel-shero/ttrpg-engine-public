"""GM-08 harden local runtime exploration acceptance tests.

Close GM-03 local exploration acceptance gaps with actual authenticated runtime
gateway tests for SQLite and disposable PostgreSQL. Exercise distinct novel
GM-issued decisions and complete player/GM result projections, preserving
recovery and encounter workstreams.

All tests run in-process against the local WSGI gateway with no external
ChatGPT connection. Mocked RNG is used only where zero-draw is explicitly
asserted; the unmocked RNG smoke test validates receipt consistency without a
predetermined result and independently recomputes the mechanical result from
recorded inputs.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.operations import test_staging_mcp as staging
from tests.storage.postgres.test_parity import DisposablePostgres
from ttrpg_engine.commands import ActorAccess, clock_handler
from ttrpg_engine.commands.clock import CLOCK_ADVANCE, CLOCK_RULES_VERSION
from ttrpg_engine.contracts import (
    Command, ContractError, ErrorCode, Role, Visibility,
)
from ttrpg_engine.operations.runtime_gateway import (
    CAMPAIGN as RUNTIME_CAMPAIGN, ACTOR, GM, build_runtime_gateway,
)
from ttrpg_engine.operations.staging_rehearsal import _command
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository

HOST = staging.HOST
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"
DEGREE_ORDER = ("critical_failure", "failure", "success", "critical_success")

# Six campaign-scoped tables, mirroring the REC-02 recovery harness snapshot.
SNAPSHOT_TABLES = (
    "campaigns", "action_grants", "intents",
    "roll_receipts", "events", "command_results",
)


def _wire_command(decision: str, revision: int, target: str = "crossing") -> dict:
    """Build a wire command for a runtime exploration check."""
    cmd = _command(
        decision, "pf2e.check", revision,
        campaign=RUNTIME_CAMPAIGN, actor=ACTOR,
        target=target, visibility=Visibility.PUBLIC,
    )
    return cmd.to_mapping()


def _recompute_degree(selected_die: int, modifier: int, dc: int) -> str:
    """Independently recompute the PF2e final degree from recorded inputs."""
    total = selected_die + modifier
    if total >= dc + 10:
        base = "critical_success"
    elif total >= dc:
        base = "success"
    elif total <= dc - 10:
        base = "critical_failure"
    else:
        base = "failure"
    order = DEGREE_ORDER
    idx = order.index(base)
    if selected_die == 20:
        return order[min(len(order) - 1, idx + 1)]
    if selected_die == 1:
        return order[max(0, idx - 1)]
    return base


class GM08AcceptanceBase:
    """Repository-agnostic GM-08 acceptance tests.

    Concrete subclasses must configure self.app, self.token, self.player,
    self.gm, self.key, self.repository, _table_prefix, _param and _reopen()
    in setUp.
    """

    request = staging.StagingMcpTests.request
    rpc = staging.StagingMcpTests.rpc
    tool = staging.StagingMcpTests.tool

    # Database-agnostic table reference and parameter placeholder.
    _table_prefix = ""
    _param = "?"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _issue(self, decision: str, target: str = "crossing", revision: int = 0, dc: int = 15):
        self.token = self.gm
        return self.tool(
            "issue_exploration_check", decision=decision, target=target,
            revision=revision, dc=dc,
        )

    def _execute(self, command: dict, *, roll: int | None = None):
        self.token = self.player
        if roll is not None:
            with patch(RANDOM, return_value=roll) as rng:
                result = self.tool("submit_command", command=command)["structuredContent"]
            return result, rng
        result = self.tool("submit_command", command=command)["structuredContent"]
        return result, None

    def _error_code(self, mcp_result: dict) -> str:
        return mcp_result["structuredContent"]["error"]["code"]

    def _table_ref(self, name: str) -> str:
        """Return the database-agnostic fully qualified table name."""
        if self._table_prefix:
            return f'"{self._table_prefix}"."ttrpg_{name}"'
        return name

    def _snapshot(self) -> dict:
        """Return complete campaign-scoped durable state across all six tables.

        Mirrors the REC-02 recovery harness: campaigns, action_grants, intents,
        roll_receipts, events, command_results — every row for the campaign.
        Each test uses an isolated database/schema so reading all rows is safe.
        """
        with self.repository.transaction() as tx:
            state = {}
            for name in SNAPSHOT_TABLES:
                rows = tx._db.execute(
                    f"SELECT * FROM {self._table_ref(name)} ORDER BY 1, 2",
                ).fetchall()
                state[name] = tuple(rows)
            return state

    def _internal_receipt_id(self, public_receipt_id: str) -> str | None:
        """Map a public receipt ID to its internal receipt_id via HMAC."""
        with self.repository.transaction() as tx:
            events = tx.events(RUNTIME_CAMPAIGN)
            for event in events:
                if event.receipt_id is not None:
                    if self._public_receipt_id_for_event(event) == public_receipt_id:
                        return event.receipt_id
            return None

    def _public_receipt_id_for_event(self, event) -> str:
        """Recompute the public receipt ID from an event's internal identity."""
        body = json.dumps(
            ["receipt", event.campaign_id, event.event_id],
            separators=(",", ":"),
        ).encode("utf-8")
        return hmac.digest(self.key, body, "sha256").hex()

    def _gm_receipt(self, public_receipt_id: str) -> dict:
        """Read the complete GM receipt directly from the repository.

        Looks up the internal receipt_id from the public receipt_id, then reads
        the full receipt data including check details (redacted from player
        views).
        """
        internal_id = self._internal_receipt_id(public_receipt_id)
        if internal_id is None:
            raise AssertionError(
                f"public receipt {public_receipt_id} not found in campaign events",
            )
        with self.repository.transaction() as tx:
            events = tx.events(RUNTIME_CAMPAIGN)
            receipts: dict[tuple[str, str], dict] = {}
            for event in events:
                if event.receipt_id is not None:
                    data = tx.receipt(RUNTIME_CAMPAIGN, event.receipt_id)
                    if data is not None:
                        receipts[(RUNTIME_CAMPAIGN, event.receipt_id)] = data
            view = CampaignViews(
                ViewAccess(RUNTIME_CAMPAIGN, Role.TRUSTED_GM),
                events, public_id_key=self.key,
            )
            return view.gm_receipt(internal_id, receipts)

    def _assert_cost_recorded(self, public_receipt_id: str, expected_cost: int) -> None:
        """Finding 5: explicitly verify persisted action cost from the receipt."""
        internal_id = self._internal_receipt_id(public_receipt_id)
        if internal_id is None:
            raise AssertionError(f"no receipt found for public ID {public_receipt_id}")
        with self.repository.transaction() as tx:
            events = tx.events(RUNTIME_CAMPAIGN)
            for event in events:
                if event.receipt_id == internal_id:
                    self.assertEqual(event.payload["action_cost"], expected_cost)
                    return
        raise AssertionError(f"no event found for receipt {internal_id}")

    def _assert_rejected_without_side_effects(
        self, command: dict, expected_code: str,
    ) -> None:
        """Prove zero RNG calls and unchanged durable state for rejected requests.

        Finding 3: every rejection type is validated for zero RNG draws and
        byte-identical durable state across all six tables.
        """
        self.token = self.player
        with patch(RANDOM, side_effect=AssertionError("rejected request must not draw")) as draw:
            before = self._snapshot()
            mcp_result = self.tool("submit_command", command=command)
            after = self._snapshot()
            draw.assert_not_called()
        self.assertTrue(mcp_result["isError"], mcp_result)
        denied = mcp_result["structuredContent"]
        self.assertEqual(denied["error"]["code"], expected_code)
        self.assertEqual(before, after, "rejected request mutated durable state")

    def _assert_cumulative_expenditure(self, expected_total: int) -> None:
        """Finding 5: explicitly verify cumulative action cost from persisted events."""
        with self.repository.transaction() as tx:
            events = tx.events(RUNTIME_CAMPAIGN)
        spent = sum(
            e.payload.get("action_cost", 0)
            for e in events
            if e.payload and e.payload.get("action_cost") is not None
        )
        self.assertEqual(spent, expected_total)
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(RUNTIME_CAMPAIGN), expected_total)
        self.assertEqual([event.sequence for event in events], list(range(1, expected_total + 1)))

    # ------------------------------------------------------------------
    # Findings 1, 2, 4, 5, 6, 7
    # ------------------------------------------------------------------

    def test_exact_retry_complete_receipt_match(self) -> None:
        """Finding 1: exact retry returns the same complete receipt, not just ID."""
        self.assertEqual(
            self._issue("retry_complete", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("retry_complete", 0)
        result_1, _ = self._execute(command, roll=14)
        self.assertEqual(result_1["result"]["status"], "committed")
        receipt_1 = result_1["result"]["public_receipt_id"]
        gm_1 = self._gm_receipt(receipt_1)
        public_1 = self.tool("get_public_receipt", receipt_id=receipt_1)["structuredContent"]
        before = self._snapshot()

        with patch(RANDOM, side_effect=AssertionError("exact retry must not draw")):
            result_2 = self.tool("submit_command", command=command)["structuredContent"]
        self.assertEqual(result_2, result_1)
        self.assertEqual(self.tool("get_public_receipt", receipt_id=receipt_1)["structuredContent"], public_1)
        self.assertEqual(self._snapshot(), before)
        gm_2 = self._gm_receipt(receipt_1)
        self.assertEqual(gm_1, gm_2, "exact retry must reproduce the complete receipt")

    def test_reopen_complete_receipt_continuity(self) -> None:
        """Finding 1 + 6: reopen with a new repository instance preserves complete receipts."""
        self.assertEqual(
            self._issue("reopen_complete", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("reopen_complete", 0)
        result_1, _ = self._execute(command, roll=9)
        receipt_1 = result_1["result"]["public_receipt_id"]
        gm_1 = self._gm_receipt(receipt_1)
        public_1 = self.tool("get_public_receipt", receipt_id=receipt_1)["structuredContent"]
        before = self._snapshot()

        self._reopen_new_repository()

        self.token = self.player
        fetched = self.tool("get_public_receipt", receipt_id=receipt_1)["structuredContent"]
        self.assertEqual(fetched, public_1)
        gm_2 = self._gm_receipt(receipt_1)
        self.assertEqual(gm_1, gm_2, "reopen must preserve the complete GM receipt")

        with patch(RANDOM, side_effect=AssertionError("reopen retry must not draw")):
            result_2 = self.tool("submit_command", command=command)["structuredContent"]
        self.assertEqual(result_2, result_1)
        self.assertEqual(self._snapshot(), before)
        gm_3 = self._gm_receipt(receipt_1)
        self.assertEqual(gm_1, gm_3, "post-reopen retry must reproduce the complete receipt")

    def test_gm_complete_receipt_visibility_and_player_redaction(self) -> None:
        """Finding 2: GM sees complete receipt; player sees redacted projection."""
        self.assertEqual(
            self._issue("visibility_complete", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("visibility_complete", 0)
        result, _ = self._execute(command, roll=17)
        self.assertEqual(result["result"]["status"], "committed")
        receipt_id = result["result"]["public_receipt_id"]

        # Player view is redacted.
        self.token = self.player
        public_receipt = self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"]
        self.assertEqual(result["result"], {"status": "committed", "public_receipt_id": receipt_id})
        self.assertEqual(public_receipt, {"id": receipt_id, "status": "recorded", "degree": "success"})

        # Compare the complete authorized projection with the actual durable receipt.
        # Runtime exploration grants have no followup; do not invent one.
        internal_id = self._internal_receipt_id(receipt_id)
        self.assertIsNotNone(internal_id)
        with self.repository.transaction() as tx:
            stored = tx.receipt(RUNTIME_CAMPAIGN, internal_id)
        self.assertEqual(set(stored), {"check"})
        self.assertEqual(self._gm_receipt(receipt_id), {"id": internal_id, "receipt": stored})
        check = stored["check"]
        self.assertEqual(check["raw_draws"], [18])
        self.assertEqual(check["selected_die"], 18)
        self.assertEqual(check["dc"], 15)
        self.assertEqual(check["total"], 22)
        self.assertEqual(check["final_degree"], public_receipt["degree"])
        self.assertEqual(check["generator_kind"], "os_secrets")

    def test_stale_rejection_through_authenticated_gateway(self) -> None:
        """Finding 4: stale revision rejected via the authenticated runtime gateway."""
        self.assertEqual(
            self._issue("gateway_stale", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("gateway_stale", 0)
        # Commit a legitimate intervening deterministic event through the trusted
        # internal clock service (not a player/GM runtime gateway tool).
        clock = _command("stale-clock", CLOCK_ADVANCE, 0, campaign=RUNTIME_CAMPAIGN,
                         actor=GM, rules=CLOCK_RULES_VERSION, target_tick=1)
        with patch(RANDOM, side_effect=AssertionError("clock must not draw")) as draw:
            clock_result = clock_handler(self.repository)(clock, ActorAccess(RUNTIME_CAMPAIGN, GM, Role.TRUSTED_GM))
            draw.assert_not_called()
        self.assertEqual(clock_result["revision"], 1)
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(RUNTIME_CAMPAIGN), 1)
            events = tx.events(RUNTIME_CAMPAIGN)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "clock.advanced")
        self.assertIsNone(events[0].receipt_id)
        self.token = self.player
        with patch(RANDOM, side_effect=AssertionError("stale retry must not draw")):
            before = self._snapshot()
            mcp_result = self.tool("submit_command", command=command)
            after = self._snapshot()
        self.assertTrue(mcp_result["isError"], mcp_result)
        denied = mcp_result["structuredContent"]
        self.assertEqual(denied["error"]["code"], str(ErrorCode.STALE_REVISION))
        self.assertEqual(before, after, "stale rejection must not mutate durable state")

    def test_stale_rejection_supplementary_storage_level(self) -> None:
        """Finding 4: storage-level stale revision test as supplementary coverage."""
        with self.repository.transaction() as tx:
            tx.create_campaign("supplementary-stale")
            command_a = Command.from_mapping({
                "schema_version": 1,
                "campaign_id": "supplementary-stale",
                "request_id": "supplementary-stale-request-a",
                "intent_id": "supplementary-stale-intent-a",
                "action_id": "supplementary-stale-action-a",
                "expected_revision": 0,
                "action": "pf2e.check",
                "actor_id": ACTOR,
                "target_id": "crossing",
                "rules_version": "pf2e-remaster-1.0",
                "visibility": "public",
                "parameters": {},
            })
            self.assertIsNone(tx.reserve(command_a))
            command_b = command_a.to_mapping() | {
                "request_id": "supplementary-stale-request-b",
                "intent_id": "supplementary-stale-intent-b",
                "action_id": "supplementary-stale-action-b",
                "expected_revision": 1,
            }
            with self.assertRaises(ContractError) as failure:
                tx.reserve(Command.from_mapping(command_b))
        self.assertEqual(failure.exception.code, ErrorCode.STALE_REVISION)

    def test_revision_and_budget_accounting(self) -> None:
        """Finding 5: explicit revision and action-budget accounting."""
        self.assertEqual(
            self._issue("budget_alpha", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("budget_alpha", 0)
        result, _ = self._execute(command, roll=10)
        self.assertEqual(result["result"]["status"], "committed")
        receipt_1 = result["result"]["public_receipt_id"]
        self._assert_cost_recorded(receipt_1, 1)
        self._assert_cumulative_expenditure(1)

        # Budget is 6 cost-1 checks. Issue and commit 5 more (total 6).
        for i in range(1, 6):
            self.assertEqual(
                self._issue(f"budget_{i}", "crossing", i, 15)["structuredContent"],
                {"status": "issued"},
            )
            command = _wire_command(f"budget_{i}", i)
            result, _ = self._execute(command, roll=10)
            self.assertEqual(result["result"]["status"], "committed")
            self._assert_cost_recorded(result["result"]["public_receipt_id"], 1)
            self._assert_cumulative_expenditure(i + 1)

        # The 7th issue exceeds the budget.
        before = self._snapshot()
        with patch(RANDOM, side_effect=AssertionError("exhausted grant must not draw")) as draw:
            denied = self._issue("budget_6", "crossing", 6, 15)
            draw.assert_not_called()
        self.assertTrue(denied["isError"])
        self.assertEqual(self._error_code(denied), "action_conflict")
        # Finding 3: exhausted-budget rejection leaves durable state unchanged.
        self.assertEqual(before, self._snapshot(), "exhausted-budget rejection mutated state")

    def test_exhausted_budget_rejected_no_draw(self) -> None:
        """Finding 3 + 5: exhausted-budget rejection proves zero RNG calls + no state change."""
        for i in range(6):
            self.assertEqual(
                self._issue(f"budget_nodraw_{i}", "crossing", i, 15)["structuredContent"],
                {"status": "issued"},
            )
            command = _wire_command(f"budget_nodraw_{i}", i)
            result, _ = self._execute(command, roll=10)
            self.assertEqual(result["result"]["status"], "committed")
        before = self._snapshot()
        # The 7th issue is rejected at grant time (budget exhausted), before any RNG draw.
        with patch(RANDOM, side_effect=AssertionError("exhausted grant must not draw")) as draw:
            denied = self._issue("budget_nodraw_6", "crossing", 6, 15)
            draw.assert_not_called()
        self.assertTrue(denied["isError"])
        self.assertEqual(self._error_code(denied), "action_conflict")
        # Finding 3: exhausted-budget rejection leaves durable state unchanged.
        self.assertEqual(before, self._snapshot(), "exhausted-budget rejection mutated state")

    def test_unmocked_rng_recompute_mechanical_result(self) -> None:
        """Finding 7: independently recompute the unmocked receipt's mechanical result."""
        self.assertEqual(
            self._issue("smoke_recompute", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("smoke_recompute", 0)
        result, _ = self._execute(command)
        self.assertEqual(result["result"]["status"], "committed")
        receipt_id = result["result"]["public_receipt_id"]
        gm_receipt = self._gm_receipt(receipt_id)
        check = gm_receipt["receipt"]["check"]

        # The runtime grant uses modifier=4.
        modifier = 4
        dc = check["dc"]
        self.assertEqual(dc, 15)
        self.assertEqual(check["breakdown"]["total_modifier"], modifier)
        self.assertEqual(check["generator_kind"], "os_secrets")
        selected_die = check["selected_die"]
        self.assertIn(selected_die, range(1, 21))
        self.assertEqual(check["raw_draws"], [selected_die])
        expected_total = selected_die + modifier
        self.assertEqual(expected_total, check["total"])

        expected_degree = _recompute_degree(selected_die, modifier, dc)
        self.assertEqual(expected_degree, check["final_degree"])

        # Exact retry after unmocked draw returns the same complete receipt.
        with patch(RANDOM, side_effect=AssertionError("smoke retry must not draw")):
            result_2 = self.tool("submit_command", command=command)["structuredContent"]
        self.assertEqual(result_2, result)
        gm_receipt_2 = self._gm_receipt(receipt_id)
        self.assertEqual(gm_receipt, gm_receipt_2)

    # ------------------------------------------------------------------
    # Finding 3: rejected requests prove zero RNG calls + unchanged state.
    # ------------------------------------------------------------------

    def test_player_cannot_declare_checks(self) -> None:
        self.token = self.player
        before = self._snapshot()
        with patch(RANDOM, side_effect=AssertionError("player grant must not draw")) as draw:
            denied = self.rpc(staging.rpc(
                "tools/call", name="issue_exploration_check",
                arguments={"decision": "ridge_scan", "target": "trail", "revision": 0, "dc": 15},
            ))
            draw.assert_not_called()
        self.assertIn("error", denied)
        self.assertEqual(before, self._snapshot())

    def test_gm_issues_distinct_novel_checks(self) -> None:
        self.assertEqual(
            self._issue("ridge_scan", "trail", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command_1 = _wire_command("ridge_scan", 0, "trail")
        result_1, _ = self._execute(command_1, roll=14)
        self.assertEqual(result_1["result"]["status"], "committed")
        self.assertEqual(
            self._issue("ford_check", "ruins", 1, 18)["structuredContent"],
            {"status": "issued"},
        )
        command_2 = _wire_command("ford_check", 1, "ruins")
        result_2, _ = self._execute(command_2, roll=7)
        self.assertEqual(result_2["result"]["status"], "committed")
        receipt_1 = result_1["result"]["public_receipt_id"]
        receipt_2 = result_2["result"]["public_receipt_id"]
        self.assertNotEqual(receipt_1, receipt_2)
        self.assertEqual(self._gm_receipt(receipt_1)["receipt"]["check"]["dc"], 15)
        self.assertEqual(self._gm_receipt(receipt_2)["receipt"]["check"]["dc"], 18)
        self._assert_cumulative_expenditure(2)

    def test_foreign_campaign_rejected(self) -> None:
        command = _wire_command("foreign_check", 0)
        foreign = command | {"campaign_id": "other-campaign"}
        self.token = self.player
        self._assert_rejected_without_side_effects(foreign, "access_denied")

    def test_ungranted_action_rejected(self) -> None:
        command = _wire_command("ungranted_check", 0)
        self.token = self.player
        self._assert_rejected_without_side_effects(command, "access_denied")

    def test_tampered_command_rejected(self) -> None:
        self.assertEqual(
            self._issue("tamper_check", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("tamper_check", 0)
        result, _ = self._execute(command, roll=13)
        self.assertEqual(result["result"]["status"], "committed")
        before = self._snapshot()
        tampered = _wire_command("tamper_check", 0)
        tampered["parameters"] = dict(tampered["parameters"], dc=99)
        self._assert_rejected_without_side_effects(tampered, "access_denied")
        self.assertEqual(before, self._snapshot(), "tampered rejection mutated durable state")

    def test_invalid_command_rejected(self) -> None:
        self.assertEqual(
            self._issue("invalid_check", "crossing", 0, 15)["structuredContent"],
            {"status": "issued"},
        )
        command = _wire_command("invalid_check", 0)
        self._assert_rejected_without_side_effects(
            command | {"schema_version": "1"}, "invalid_command",
        )
        self._assert_rejected_without_side_effects(
            command | {"schema_version": 999}, "action_conflict",
        )

    def test_full_receipt_replay(self) -> None:
        decisions = ["replay_alpha", "replay_beta", "replay_gamma"]
        receipts = []
        gm_receipts = []
        for i, decision in enumerate(decisions):
            self.assertEqual(
                self._issue(decision, "crossing", i, 15)["structuredContent"],
                {"status": "issued"},
            )
            command = _wire_command(decision, i)
            result, _ = self._execute(command)
            self.assertEqual(result["result"]["status"], "committed")
            receipt_id = result["result"]["public_receipt_id"]
            receipts.append(receipt_id)
            gm_receipts.append(self._gm_receipt(receipt_id))
        self.assertEqual(len({*receipts}), 3)
        self._reopen_new_repository()
        self.token = self.player
        events = self.tool("list_events", cursor=None, limit=10)["structuredContent"]
        self.assertEqual(len(events["items"]), 3)
        for receipt_id, expected_gm in zip(receipts, gm_receipts):
            fetched = self.tool("get_public_receipt", receipt_id=receipt_id)["structuredContent"]
            self.assertEqual(fetched["id"], receipt_id)
            self.assertEqual(fetched["status"], "recorded")
            self.assertEqual(self._gm_receipt(receipt_id), expected_gm)
        self.token = self.gm
        revision = self.rpc(staging.rpc("tools/call", name="get_current_check", arguments={}))
        self.assertNotIn("error", revision)


class GM08SQLiteAcceptanceTests(GM08AcceptanceBase, unittest.TestCase):
    _table_prefix = ""
    _param = "?"

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = Path(self._dir.name) / "gm08.sqlite"
        self.player = secrets.token_urlsafe(32)
        self.gm = secrets.token_urlsafe(32)
        self.key = secrets.token_bytes(32)
        self.repository = SQLiteRepository(self.db_path)
        with self.repository.transaction() as tx:
            tx.create_campaign(RUNTIME_CAMPAIGN)
        self.app = build_runtime_gateway(
            self.repository, self.key,
            player_token=self.player, operator_token=self.gm, allowed_host=HOST,
        )

    def _reopen(self) -> None:
        self.app = build_runtime_gateway(
            self.repository, self.key,
            player_token=self.player, operator_token=self.gm, allowed_host=HOST,
        )

    def _reopen_new_repository(self) -> None:
        """Finding 6: reopen using a newly constructed repository instance."""
        self.repository = SQLiteRepository(self.db_path)
        self.app = build_runtime_gateway(
            self.repository, self.key,
            player_token=self.player, operator_token=self.gm, allowed_host=HOST,
        )


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"),
                     "disposable PostgreSQL DSN not configured")
class GM08PostgresAcceptanceTests(DisposablePostgres, GM08AcceptanceBase, unittest.TestCase):
    _table_prefix = None  # schema-qualified below
    _param = "%s"

    def setUp(self) -> None:
        self.setup_postgres()
        self.player = secrets.token_urlsafe(32)
        self.gm = secrets.token_urlsafe(32)
        self.key = secrets.token_bytes(32)
        self._table_prefix = self.schema
        with self.repository.transaction() as tx:
            tx.create_campaign(RUNTIME_CAMPAIGN)
        self.app = build_runtime_gateway(
            self.repository, self.key,
            player_token=self.player, operator_token=self.gm, allowed_host=HOST,
        )

    def _reopen(self) -> None:
        self.app = build_runtime_gateway(
            self.repository, self.key,
            player_token=self.player, operator_token=self.gm, allowed_host=HOST,
        )

    def _reopen_new_repository(self) -> None:
        """Finding 6: reopen using a newly constructed repository instance."""
        self.repository = PostgresRepository(self.connect, schema=self.schema)
        self._table_prefix = self.schema
        self.app = build_runtime_gateway(
            self.repository, self.key,
            player_token=self.player, operator_token=self.gm, allowed_host=HOST,
        )


if __name__ == "__main__":
    unittest.main()
