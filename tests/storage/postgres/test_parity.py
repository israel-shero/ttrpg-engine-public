import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4
from unittest.mock import patch

from ttrpg_engine.commands import ActorAccess, CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.postgres import SCHEMA_VERSION, PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError
from tests.concurrency.interruption import run_gated_processes

RUNTIME_CAMPAIGN = "synthetic-runtime-postgres-recovery"
RUNTIME_RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"


def command(**changes):
    return Command.from_mapping({
        "schema_version": 1, "campaign_id": "synthetic", "request_id": "request-1",
        "intent_id": "intent-1", "action_id": "slot-1", "expected_revision": 0,
        "action": "pf2e.check", "actor_id": "actor-1", "target_id": None,
        "rules_version": "v1", "visibility": "secret", "parameters": {},
    } | changes)


def complete(tx, request):
    event = EventEnvelope(
        1, f"event-{request.request_id}", request.campaign_id, request.expected_revision + 1,
        None, request.actor_id, request.rules_version, 0, request.visibility,
        f"receipt-{request.request_id}", "check.resolved", {}, "Synthetic rules",
    )
    tx.commit_outcome(request, event, {"die": 11}, {"receipt_id": event.receipt_id})


def runtime_command() -> Command:
    return Command.from_mapping({
        "schema_version": 1,
        "campaign_id": RUNTIME_CAMPAIGN,
        "request_id": "postgres-recovery-request",
        "intent_id": "postgres-recovery-intent",
        "action_id": "postgres-recovery-action",
        "expected_revision": 0,
        "action": "pf2e.check",
        "actor_id": "runtime-scout",
        "target_id": "crossing",
        "rules_version": PF2E_REMASTER_RULES_VERSION,
        "visibility": "public",
        "parameters": {},
    })


class RepositoryContract:
    def setUp(self):
        with self.repository.transaction() as tx:
            tx.create_campaign("synthetic")

    def test_retry_and_conflicts(self):
        request = command()
        with self.repository.transaction() as tx:
            self.assertIsNone(tx.reserve(request))
            complete(tx, request)
        with self.repository.transaction() as tx:
            self.assertEqual(tx.reserve(request), {"receipt_id": "receipt-request-1"})
            self.assertEqual(tx.campaign_revision("synthetic"), 1)
            self.assertEqual(tx.events("synthetic")[0].visibility, "secret")
            self.assertEqual(tx.receipt("synthetic", "receipt-request-1"), {"die": 11})
            self.assertIsNone(tx.receipt("other", "receipt-request-1"))
            for changes, expected in (
                ({"parameters": {"changed": True}}, ErrorCode.REQUEST_CONFLICT),
                ({"request_id": "another"}, ErrorCode.STALE_REVISION),
                ({"request_id": "another", "expected_revision": 1}, ErrorCode.ACTION_CONFLICT),
            ):
                with self.subTest(changes=changes), self.assertRaises(ContractError) as failure:
                    tx.reserve(command(**changes))
                self.assertEqual(failure.exception.code, expected)

    def test_independent_transactions_race(self):
        request = command()
        start = Barrier(2, timeout=5)

        def resolve(_):
            start.wait()
            with self.repository.transaction() as tx:
                previous = tx.reserve(request)
                if previous is not None:
                    return previous
                complete(tx, request)
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(resolve, range(2)),
                                  [None, {"receipt_id": "receipt-request-1"}])
        with self.repository.transaction() as tx:
            self.assertEqual(len(tx.events("synthetic")), 1)

    def test_outer_rollback_and_receipt_collision_savepoint(self):
        request = command()
        with self.assertRaisesRegex(RuntimeError, "injected failure"):
            with self.repository.transaction() as tx:
                tx.reserve(request)
                complete(tx, request)
                raise RuntimeError("injected failure")
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision("synthetic"), 0)
            self.assertEqual(tx.events("synthetic"), ())
            self.assertIsNone(tx.receipt("synthetic", "receipt-request-1"))
            self.assertIsNone(tx.reserve(request))
            complete(tx, request)
            next_request = command(request_id="request-2", intent_id="intent-2",
                                   action_id="slot-2", expected_revision=1)
            tx.reserve(next_request)
            bad_event = EventEnvelope(
                1, "event-2", "synthetic", 2, None, "actor-1", "v1", 0, "secret",
                "receipt-request-1", "check.resolved", {}, "Synthetic rules",
            )
            with self.assertRaises(self.integrity_error):
                tx.commit_outcome(next_request, bad_event, {}, {})
            self.assertEqual(tx.campaign_revision("synthetic"), 1)
            complete(tx, next_request)
        with self.repository.transaction() as tx:
            self.assertEqual(len(tx.events("synthetic")), 2)

    def test_runtime_grant_race_and_exact_retry(self):
        first = command(
            request_id="grant-request-1",
            intent_id="grant-intent-1",
            action_id="grant-action-1",
            parameters={"grant": {"runtime_issuer": "gm"}},
        )
        second = command(
            request_id="grant-request-2",
            intent_id="grant-intent-2",
            action_id="grant-action-2",
            parameters={"grant": {"runtime_issuer": "gm"}},
        )
        start = Barrier(2, timeout=5)

        def issue(request):
            start.wait()
            try:
                with self.repository.transaction() as tx:
                    tx.save_action_grant(request, {
                        "command": request.to_mapping(),
                        "slot": {
                            "action_id": request.action_id,
                            "cost": 1,
                            "action_budget": 1,
                        },
                        "runtime_issuer": "gm",
                    })
                return request.request_id
            except ContractError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [winner for winner in pool.map(issue, (first, second)) if winner]
        self.assertEqual(len(winners), 1)

        with self.repository.transaction() as tx:
            grants = tx._action_grants("synthetic")
            self.assertEqual(len(grants), 1)
            tx.save_action_grant(first if winners[0] == first.request_id else second, {
                "command": (first if winners[0] == first.request_id else second).to_mapping(),
                "slot": {
                    "action_id": (first if winners[0] == first.request_id else second).action_id,
                    "cost": 1,
                    "action_budget": 1,
                },
                "runtime_issuer": "gm",
            })


class SQLiteContract(RepositoryContract, unittest.TestCase):
    def setUp(self):
        import sqlite3

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repository = SQLiteRepository(Path(temporary.name) / "synthetic.sqlite")
        self.integrity_error = sqlite3.IntegrityError
        super().setUp()


class DisposablePostgres:
    def setup_postgres(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict

        options = conninfo_to_dict(os.environ["TTRPG_TEST_POSTGRES_DSN"])
        host = options.get("host", "")
        hostaddr = options.get("hostaddr", "")
        if (not (host.startswith("/") or host in ("localhost", "127.0.0.1", "::1"))
                or "," in host or hostaddr not in ("", "127.0.0.1", "::1")
                or "service" in options or os.environ.get("PGSERVICE") or os.environ.get("PGHOSTADDR")):
            raise ValueError("PostgreSQL test DSN must name only a local disposable instance")
        self.schema = "ttrpg_test_" + uuid4().hex
        self.connect = lambda: psycopg.connect(**options)
        self.integrity_error = psycopg.IntegrityError
        identifier = sql.Identifier(self.schema)
        with self.connect() as db:
            db.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))

        def drop_test_schema():
            with self.connect() as db:
                db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))

        self.addCleanup(drop_test_schema)
        self.repository = PostgresRepository(self.connect, schema=self.schema)


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "disposable PostgreSQL DSN not configured")
class PostgresContract(DisposablePostgres, RepositoryContract, unittest.TestCase):
    def setUp(self):
        self.setup_postgres()
        super().setUp()

    def create_runtime_schema(self, *, grant: bool):
        from psycopg import sql

        schema = "ttrpg_test_" + uuid4().hex
        identifier = sql.Identifier(schema)
        with self.connect() as db:
            db.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))

        def drop_schema():
            with self.connect() as db:
                db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))

        self.addCleanup(drop_schema)
        repository = PostgresRepository(self.connect, schema=schema)
        with repository.transaction() as tx:
            tx.create_campaign(RUNTIME_CAMPAIGN)
        grants = DurableCheckGrants(repository)
        policy = RuntimeCheckPolicy(
            "runtime-player", frozenset({"crossing"}), frozenset({4}), 1,
        )
        gm = ActorAccess(RUNTIME_CAMPAIGN, "runtime-gm", Role.TRUSTED_GM)
        declared = runtime_command()
        if grant:
            with patch(RUNTIME_RANDOM) as draw:
                grants.issue_runtime(declared, policy, gm, dc=15, modifier=4, cost=1)
                draw.assert_not_called()
        return schema, repository, grants, policy, gm, declared

    def runtime_snapshot(self, repository):
        with repository.transaction() as tx:
            campaign = RUNTIME_CAMPAIGN
            return {
                "revision": tx.campaign_revision(campaign),
                "grant": tx.action_grant(campaign, "postgres-recovery-action"),
                "current_grant": tx.current_runtime_grant(campaign),
                "intent_count": tx._db.execute(
                    "SELECT COUNT(*) FROM ttrpg_intents WHERE campaign = %s", (campaign,),
                ).fetchone()[0],
                "intent_records": tx._db.execute(
                    "SELECT request, intent, action, payload_hash, command_json "
                    "FROM ttrpg_intents WHERE campaign = %s ORDER BY request",
                    (campaign,),
                ).fetchall(),
                "receipt_count": tx._db.execute(
                    "SELECT COUNT(*) FROM ttrpg_roll_receipts WHERE campaign = %s", (campaign,),
                ).fetchone()[0],
                "event_count": tx._db.execute(
                    "SELECT COUNT(*) FROM ttrpg_events WHERE campaign = %s", (campaign,),
                ).fetchone()[0],
                "result_count": tx._db.execute(
                    "SELECT COUNT(*) FROM ttrpg_command_results WHERE campaign = %s", (campaign,),
                ).fetchone()[0],
                "receipt_records": tx._db.execute(
                    "SELECT receipt, payload_json FROM ttrpg_roll_receipts WHERE campaign = %s ORDER BY receipt",
                    (campaign,),
                ).fetchall(),
                "result_records": tx._db.execute(
                    "SELECT request, result_json FROM ttrpg_command_results WHERE campaign = %s ORDER BY request",
                    (campaign,),
                ).fetchall(),
                "events": tx.events(campaign),
            }

    def assert_runtime_projections(self, repository, *, has_grant: bool, committed: bool) -> str | None:
        grants = DurableCheckGrants(repository)
        with repository.transaction() as tx:
            events = tx.events(RUNTIME_CAMPAIGN)
            receipts = {
                (RUNTIME_CAMPAIGN, event.receipt_id): tx.receipt(RUNTIME_CAMPAIGN, event.receipt_id)
                for event in events
            }
        player = CampaignViews(
            ViewAccess(RUNTIME_CAMPAIGN, Role.PLAYER), events,
            public_id_key=bytes(range(32)),
        )
        gm = CampaignViews(
            ViewAccess(RUNTIME_CAMPAIGN, Role.TRUSTED_GM), events,
            public_id_key=bytes(range(32)),
        )
        if not committed:
            self.assertEqual(player.public_events()["events"], [])
            self.assertEqual(gm.gm_state()["revision"], 0)
            self.assertEqual(grants.current_runtime(RUNTIME_CAMPAIGN, public_only=True) is not None, has_grant)
            return None

        public_events = player.public_events()["events"]
        self.assertEqual(len(public_events), 1)
        public_receipt_id = public_events[0]["receipt"]
        self.assertTrue(public_receipt_id)
        self.assertEqual(gm.gm_state()["revision"], 1)
        self.assertIsNone(grants.current_runtime(RUNTIME_CAMPAIGN, public_only=True))
        public_receipt = player.public_receipt(
            public_receipt_id,
            read_receipt=lambda receipt_id: receipts[(RUNTIME_CAMPAIGN, receipt_id)],
        )
        self.assertIn("degree", public_receipt)
        self.assertNotIn("raw_draws", public_receipt)
        event = events[0]
        self.assertEqual(public_receipt["degree"], receipts[(RUNTIME_CAMPAIGN, event.receipt_id)]["check"]["final_degree"])
        gm_receipt = gm.gm_receipt(event.receipt_id, receipts)
        self.assertIn("check", gm_receipt["receipt"])
        self.assertIn("raw_draws", gm_receipt["receipt"]["check"])
        return public_receipt_id

    def test_runtime_process_recovery_matrix(self):
        root = Path(__file__).resolve().parents[3]
        worker_module = "tests.storage.postgres.runtime_crash_worker"
        cases = (
            ("grant_before_reservation", 100),
            ("grant_during_persistence", 101),
            ("grant_after_commit", 102),
            ("resolution_before_reservation", 103),
            ("resolution_after_reservation", 104),
            ("resolution_after_rng", 105),
            ("resolution_during_persistence", 106),
            ("resolution_mid_persistence", 108),
            ("resolution_after_commit", 107),
        )
        resolution_modes = {
            "resolution_before_reservation",
            "resolution_after_reservation",
            "resolution_after_rng",
            "resolution_during_persistence",
            "resolution_mid_persistence",
            "resolution_after_commit",
        }
        for mode, code in cases:
            with self.subTest(mode=mode):
                schema, _, _, _, _, declared = self.create_runtime_schema(
                    grant=mode in resolution_modes,
                )
                completed = subprocess.run(
                    [sys.executable, "-m", worker_module,
                     os.environ["TTRPG_TEST_POSTGRES_DSN"], schema, mode],
                    cwd=root,
                    env=os.environ | {"PYTHONPATH": str(root)},
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(completed.returncode, code, completed.stderr.decode())
                self.assertEqual(completed.stdout, b"")
                repository = PostgresRepository(self.connect, schema=schema, migrate=False)
                snapshot = self.runtime_snapshot(repository)
                committed = mode == "resolution_after_commit"
                has_grant = mode not in {"grant_before_reservation", "grant_during_persistence"}
                self.assertEqual(snapshot["revision"], 1 if committed else 0)
                self.assertEqual(snapshot["grant"] is not None, has_grant)
                self.assertEqual(snapshot["intent_count"], 1 if committed else 0)
                self.assertEqual(len(snapshot["intent_records"]), 1 if committed else 0)
                if committed:
                    self.assertEqual(snapshot["intent_records"][0][0], declared.request_id)
                self.assertEqual(snapshot["receipt_count"], 1 if committed else 0)
                self.assertEqual(snapshot["event_count"], 1 if committed else 0)
                self.assertEqual(snapshot["result_count"], 1 if committed else 0)
                self.assertEqual(len(snapshot["receipt_records"]), 1 if committed else 0)
                self.assertEqual(len(snapshot["result_records"]), 1 if committed else 0)
                self.assertEqual(
                    sum(event.payload["action_cost"] for event in snapshot["events"]),
                    1 if committed else 0,
                )
                self.assert_runtime_projections(
                    repository, has_grant=has_grant, committed=committed,
                )

                grants = DurableCheckGrants(repository)
                policy = RuntimeCheckPolicy(
                    "runtime-player", frozenset({"crossing"}), frozenset({4}), 1,
                )
                gm = ActorAccess(RUNTIME_CAMPAIGN, "runtime-gm", Role.TRUSTED_GM)
                player = ActorAccess(RUNTIME_CAMPAIGN, "runtime-player", Role.PLAYER)
                if not has_grant:
                    with patch(RUNTIME_RANDOM) as draw:
                        grants.issue_runtime(declared, policy, gm, dc=15, modifier=4, cost=1)
                        draw.assert_not_called()
                grant_record = self.runtime_snapshot(repository)["grant"]
                self.assertEqual(grant_record["command"], declared.to_mapping())
                self.assertEqual(grant_record["runtime_issuer"], "runtime-gm")
                resolve = check_handler(CommandService(repository), grants.lookup)
                if committed:
                    before = self.runtime_snapshot(repository)
                    with patch(RUNTIME_RANDOM) as draw:
                        self.assertEqual(resolve(declared, player), {"status": "committed"})
                        self.assertEqual(resolve(declared, player), {"status": "committed"})
                        draw.assert_not_called()
                    after = self.runtime_snapshot(repository)
                    self.assertEqual(after["events"], before["events"])
                    self.assertEqual(after["receipt_records"], before["receipt_records"])
                    self.assertEqual(after["result_records"], before["result_records"])
                    self.assertEqual(after["revision"], 1)
                else:
                    with patch(RUNTIME_RANDOM, return_value=12) as draw:
                        self.assertEqual(resolve(declared, player), {"status": "committed"})
                        self.assertEqual(resolve(declared, player), {"status": "committed"})
                        draw.assert_called_once_with(20)
                    after = self.runtime_snapshot(repository)
                    self.assertEqual(after["revision"], 1)
                    self.assertEqual(after["intent_count"], 1)
                    self.assertEqual(after["intent_records"][0][0], declared.request_id)
                    self.assertEqual(after["receipt_count"], 1)
                    self.assertEqual(after["event_count"], 1)
                    self.assertEqual(after["result_count"], 1)
                    self.assertEqual(len(after["receipt_records"]), 1)
                    self.assertEqual(len(after["result_records"]), 1)
                    self.assertEqual(after["events"][0].payload["action_cost"], 1)
                    self.assert_runtime_projections(repository, has_grant=True, committed=True)

        schema, repository, grants, policy, gm, declared = self.create_runtime_schema(grant=True)
        outputs = run_gated_processes(
            [sys.executable, "-m", worker_module,
             os.environ["TTRPG_TEST_POSTGRES_DSN"], schema, "resolve_concurrently"],
            count=2,
            cwd=root,
            env=os.environ | {"PYTHONPATH": str(root)},
        )
        for output in outputs:
            self.assertEqual(output.returncode, 0, output.stderr)
        results = [json.loads(output.stdout) for output in outputs]
        public_ids = {result["public_receipt_id"] for result in results}
        self.assertEqual(len(public_ids), 1)
        public_receipt_id = next(iter(public_ids))
        self.assertTrue(public_receipt_id)
        self.assertEqual(sum(result["rng_calls"] for result in results), 1)
        self.assertTrue(all(result["result"] == {"status": "committed"} for result in results))
        snapshot = self.runtime_snapshot(repository)
        self.assertEqual(snapshot["revision"], 1)
        self.assertEqual(snapshot["intent_count"], 1)
        self.assertEqual(snapshot["intent_records"][0][0], declared.request_id)
        self.assertEqual(snapshot["receipt_count"], 1)
        self.assertEqual(snapshot["event_count"], 1)
        self.assertEqual(snapshot["result_count"], 1)
        self.assertEqual(len(snapshot["receipt_records"]), 1)
        self.assertEqual(len(snapshot["result_records"]), 1)
        self.assertEqual(snapshot["events"][0].payload["action_cost"], 1)
        with repository.transaction() as tx:
            event = snapshot["events"][0]
            row = tx._db.execute(
                "SELECT result_json FROM ttrpg_command_results WHERE campaign = %s AND request = %s",
                (RUNTIME_CAMPAIGN, declared.request_id),
            ).fetchone()
            cached = json.loads(row[0])
            self.assertEqual(cached["receipt_id"], event.receipt_id)
            self.assertEqual(tx.receipt(RUNTIME_CAMPAIGN, event.receipt_id)["check"]["raw_draws"], [9])
        self.assertEqual(
            self.assert_runtime_projections(repository, has_grant=True, committed=True),
            public_receipt_id,
        )
        before_replay = self.runtime_snapshot(repository)
        replay_outputs = run_gated_processes(
            [sys.executable, "-m", worker_module,
             os.environ["TTRPG_TEST_POSTGRES_DSN"], schema, "replay_concurrently"],
            count=2,
            cwd=root,
            env=os.environ | {"PYTHONPATH": str(root)},
        )
        for output in replay_outputs:
            self.assertEqual(output.returncode, 0, output.stderr)
        replays = [json.loads(output.stdout) for output in replay_outputs]
        self.assertEqual(
            {result["public_receipt_id"] for result in replays},
            {public_receipt_id},
        )
        self.assertEqual(sum(result["rng_calls"] for result in replays), 0)
        self.assertTrue(all(result["result"] == {"status": "committed"} for result in replays))
        after_replay = self.runtime_snapshot(repository)
        self.assertEqual(after_replay["revision"], before_replay["revision"])
        self.assertEqual(after_replay["intent_records"], before_replay["intent_records"])
        self.assertEqual(after_replay["receipt_records"], before_replay["receipt_records"])
        self.assertEqual(after_replay["events"], before_replay["events"])
        self.assertEqual(after_replay["result_records"], before_replay["result_records"])

    def test_upgrade_from_version_one_preserves_data_and_blocks_history_mutation(self):
        import psycopg

        request = command()
        with self.repository.transaction() as tx:
            tx.reserve(request)
            complete(tx, request)
        # Recreate the supported v1 layout inside the disposable test schema.
        with self.connect() as db:
            db.execute(f'SET LOCAL search_path TO "{self.schema}"')
            db.execute("DROP FUNCTION ttrpg_reject_history_mutation() CASCADE")
            db.execute("DROP TABLE ttrpg_action_grants")
            db.execute("UPDATE ttrpg_schema_version SET version = 1")
        for _ in range(2):
            with PostgresRepository(self.connect, schema=self.schema).transaction() as tx:
                self.assertEqual(tx.reserve(request), {"receipt_id": "receipt-request-1"})
        with self.connect() as db:
            db.execute(f'SET LOCAL search_path TO "{self.schema}"')
            self.assertEqual(db.execute("SELECT version FROM ttrpg_schema_version").fetchone(),
                             (SCHEMA_VERSION,))
            with self.assertRaises(psycopg.DatabaseError), db.transaction():
                db.execute("DELETE FROM ttrpg_events")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ttrpg_events").fetchone(), (1,))

    def test_grant_is_immutable_and_survives_restart(self):
        request = command()
        payload = {"command": request.to_mapping(), "dc": 15}
        with self.repository.transaction() as tx:
            tx.save_action_grant(request, payload)
            tx.save_action_grant(request, payload)
            self.assertEqual(tx.campaign_revision(request.campaign_id), request.expected_revision)
        reopened = PostgresRepository(self.connect, schema=self.schema, migrate=False)
        with reopened.transaction() as tx:
            self.assertEqual(tx.action_grant(request.campaign_id, request.action_id), payload)
            with self.assertRaises(ContractError):
                tx.save_action_grant(request, payload | {"dc": 16})

    def test_unsupported_version_and_autocommit_fail_closed(self):
        with self.connect() as db:
            db.execute(f'SET LOCAL search_path TO "{self.schema}"')
            db.execute("UPDATE ttrpg_schema_version SET version = 99")
        with self.assertRaises(StorageError):
            PostgresRepository(self.connect, schema=self.schema)

        def autocommit():
            db = self.connect()
            db.autocommit = True
            return db

        with self.assertRaises(StorageError):
            PostgresRepository(autocommit, schema=self.schema)

    def test_gateway_runs_under_restricted_role_and_replays_after_reopen(self):
        import secrets

        from psycopg import sql

        from tests.operations.test_staging_mcp import HOST, StagingMcpTests, practice_command
        from ttrpg_engine.operations.hosted_staging import bootstrap
        from ttrpg_engine.operations.staging import build_gateway

        # A dedicated login is represented by SET ROLE on the disposable test server.
        role = sql.Identifier(self.schema + "_runtime")
        schema = sql.Identifier(self.schema)
        bootstrap(self.connect, self.schema, rehearsal=True)
        with self.connect() as db:
            db.execute(sql.SQL("CREATE ROLE {}").format(role))
            db.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, role))
            db.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, role))
            db.execute(sql.SQL("GRANT UPDATE (revision) ON {}.ttrpg_campaigns TO {}").format(schema, role))
            for table in ("ttrpg_intents", "ttrpg_events", "ttrpg_roll_receipts", "ttrpg_command_results"):
                db.execute(sql.SQL("GRANT INSERT ON {}.{} TO {}").format(schema, sql.Identifier(table), role))

        def cleanup():
            with self.connect() as db:
                db.execute(sql.SQL("DROP OWNED BY {}").format(role))
                db.execute(sql.SQL("DROP ROLE {}").format(role))

        self.addCleanup(cleanup)

        def runtime():
            db = self.connect()
            db.autocommit = True
            db.execute(sql.SQL("SET ROLE {}").format(role))
            db.autocommit = False
            return db

        client = StagingMcpTests()
        client.token = secrets.token_urlsafe(32)
        operator = secrets.token_urlsafe(32)
        key = secrets.token_bytes(32)
        repository = PostgresRepository(runtime, schema=self.schema, migrate=False)

        def reopen():
            return build_gateway(
                PostgresRepository(runtime, schema=self.schema, migrate=False), key,
                gateway_token=client.token, allowed_host=HOST, rehearsal_operator_token=operator,
            )

        client.exercise_rehearsal(repository, reopen, operator)
        self.assertEqual(client.events(), [])
        result = client.tool("submit_command", command=practice_command())
        self.assertEqual(result["structuredContent"], {"result": {"status": "committed"}})
        event, = client.events()
        client.app = reopen()
        self.assertEqual(client.tool("submit_command", command=practice_command()), result)
        self.assertEqual(client.events(), [event])
        with repository.transaction() as tx:
            committed, = tx.events("synthetic-connectivity")
            stored = tx.receipt(committed.campaign_id, committed.receipt_id)
            self.assertIsNotNone(stored)
        self.assertEqual(client.tool("get_public_receipt", receipt_id=event["receipt"])["structuredContent"],
                         {"id": event["receipt"], "status": "recorded", "degree": stored["check"]["final_degree"]})
