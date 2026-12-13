"""Synthetic DB-02 adapter contract and PostgreSQL migration checks."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from tests.concurrency.interruption import ExitAfterStatement
from tests.storage.postgres.test_parity import DisposablePostgres, complete
from ttrpg_engine.contracts import Command, ContractError, ErrorCode
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.storage import postgres
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError


def command(**changes):
    return Command.from_mapping({
        "schema_version": 1,
        "campaign_id": "synthetic",
        "request_id": "deterministic-request",
        "intent_id": "deterministic-intent",
        "action_id": "deterministic-action",
        "expected_revision": 0,
        "action": "inventory.apply",
        "actor_id": "actor-1",
        "target_id": None,
        "rules_version": "v1",
        "visibility": "secret",
        "parameters": {},
    } | changes)


def event(request, **changes):
    return replace(EventEnvelope(
        1, "deterministic-event", request.campaign_id, request.expected_revision + 1, None,
        request.actor_id, request.rules_version, 0, request.visibility, None,
        "inventory.updated", {"action_id": request.action_id}, "Synthetic rules",
    ), **changes)


RESULT = {"status": "committed", "event_id": "deterministic-event", "revision": 1}


def interrupt_migration():
    import psycopg

    migrate = postgres._migrate_v3_to_v4

    def stop(db):
        migrate(ExitAfterStatement(db, "UPDATE ttrpg_schema_version", 74))

    with patch.object(postgres, "_migrate_v3_to_v4", stop):
        postgres.PostgresRepository(lambda: psycopg.connect(os.environ["TTRPG_TEST_POSTGRES_DSN"]),
                                    schema=sys.argv[1])


class DeterministicContract:
    prefix = ""

    def setUp(self):
        with self.repository.transaction() as tx:
            tx.create_campaign("synthetic")
            tx.create_campaign("other")

    def test_lost_response_and_scoped_exact_retry(self):
        request = command()
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow",
                   side_effect=AssertionError("unexpected draw")) as draw:
            with self.repository.transaction() as tx:
                self.assertIsNone(tx.reserve(request))
                self.assertIsNone(tx.completed_command("synthetic", request.request_id))
                tx.commit_event_result(request, event(request), RESULT)
            # Discard the response and reconstruct from a new repository.
            reopened = self.reopen()
            with reopened.transaction() as tx:
                self.assertEqual(tx.campaign_revision("synthetic"), 1)
                self.assertEqual(tx.events("synthetic"), (event(request),))
                self.assertEqual(tx.reserve(request), RESULT)
                self.assertEqual(tx.completed_command("synthetic", request.request_id),
                                 {"command": request.to_mapping(), "result": RESULT})
                self.assertIsNone(tx.completed_command("other", request.request_id))
                self.assertEqual(tx._db.execute(
                    f"SELECT count(*) FROM {self.prefix}roll_receipts").fetchone(), (0,))
                with self.assertRaises(ContractError) as conflict:
                    tx.reserve(command(parameters={"changed": True}))
                self.assertEqual(conflict.exception.code, ErrorCode.REQUEST_CONFLICT)
                other = command(campaign_id="other", visibility="public")
                tx.reserve(other)
                tx.commit_event_result(other, event(other, event_id="other-event"),
                                       {"status": "committed", "event_id": "other-event"})
            self.assertEqual(reopened.get_idempotency_record("synthetic", request.request_id), RESULT)
            self.assertEqual(reopened.get_idempotency_record("other", request.request_id),
                             {"status": "committed", "event_id": "other-event"})
            self.assertIsNone(reopened.get_idempotency_record("synthetic", "missing"))
            draw.assert_not_called()

    def test_concurrent_exact_retries_commit_once(self):
        gate = Barrier(2, timeout=10)
        request = command()

        def submit(_):
            gate.wait()
            with self.repository.transaction() as tx:
                previous = tx.reserve(request)
                if previous is None:
                    tx.commit_event_result(request, event(request), RESULT)
                return previous

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(submit, range(2)), [None, RESULT])
        with self.reopen().transaction() as tx:
            self.assertEqual(tx.events("synthetic"), (event(request),))
            self.assertEqual(tx.campaign_revision("synthetic"), 1)

    def test_random_unknown_and_misclassified_commits_fail_closed(self):
        for action, kind, payload in (
            ("pf2e.check", "check.resolved", {}),
            ("combat.strike", "inventory.updated", {}),
            ("encounter.start", "encounter.start", {}),
            ("set_hp", "inventory.updated", {}),
            ("inventory.apply", "check.resolved", {}),
            ("inventory.apply", "unregistered", {}),
            ("clock.advance", "inventory.updated", {}),
            ("combat.step", "encounter.act", {"action": "combat.strike"}),
            ("encounter.act", "encounter.act", {"action": "combat.strike"}),
            ("encounter.act", "encounter.act", {"action": "combat.step"}),
        ):
            with self.subTest(action=action, kind=kind), self.assertRaises(StorageError):
                request = command(action=action, parameters={"deterministic": True, "action": "combat.strike"})
                with self.repository.transaction() as tx:
                    tx.reserve(request)
                    tx.commit_event_result(request, event(request, event_type=kind, payload=payload), RESULT)
        request = command()
        with self.repository.transaction() as tx:
            tx.reserve(request)
            for change in ({"receipt_id": "forged"}, {"event_id": "wrong"}, {"revision": 2},
                           {"receipt_ids": ["forged"]}, {"status": "pending"}):
                with self.subTest(change=change), self.assertRaises(StorageError):
                    tx.commit_event_result(request, event(request), RESULT | change)
            with self.assertRaises(StorageError):
                tx.commit_event_result(request, event(request, receipt_id="forged"), RESULT)
            with self.assertRaises(StorageError):
                tx.commit_outcome(request, event(request), None, RESULT)
            self.assertEqual(tx.campaign_revision("synthetic"), 0)

    def test_random_requires_receipt_and_matching_event(self):
        request = command(action="pf2e.check")
        with self.repository.transaction() as tx:
            tx.reserve(request)
            for kind, identifier, receipt in (
                ("check.resolved", None, {"die": 11}),
                ("check.resolved", "r", None),
                ("check.resolved", "r", {}),
                ("check.resolved", "r", {"status": "committed"}),
                ("check.resolved", "r", {"die": 0}),
                ("check.resolved", "r", {"check": {"raw_draws": [5], "selected_die": 12}}),
                ("check.resolved", "r", {"check": {"raw_draws": [5], "selected_die": 5}}),
                ("inventory.updated", "r", {"die": 11}),
            ):
                with self.assertRaises(StorageError):
                    tx.commit_outcome(request, event(request, event_type=kind, receipt_id=identifier),
                                      receipt, RESULT)
            self.assertEqual(tx.events("synthetic"), ())
            self.assertEqual(tx.campaign_revision("synthetic"), 0)
            self.assertIsNone(tx.receipt("synthetic", "r"))

    def test_partial_write_and_outer_failure_roll_back(self):
        request = command()
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with self.repository.transaction() as tx:
                tx.reserve(request)
                with self.assertRaises(self.integrity_error):
                    tx.commit_event_result(request, event(request, causation_id="missing"), RESULT)
                self.assertEqual(tx.campaign_revision("synthetic"), 0)
                self.assertEqual(tx.events("synthetic"), ())
                self.assertIsNone(tx.completed_command("synthetic", request.request_id))
                tx.commit_event_result(request, event(request), RESULT)
                raise RuntimeError("interrupted")
        with self.reopen().transaction() as tx:
            self.assertEqual(tx.campaign_revision("synthetic"), 0)
            self.assertEqual(tx.events("synthetic"), ())
            self.assertIsNone(tx.completed_command("synthetic", request.request_id))
            self.assertIsNone(tx.reserve(command(request_id="new-request")))

    def test_append_only_and_receipt_foreign_keys(self):
        request = command(action="pf2e.check")
        with self.repository.transaction() as tx:
            tx.reserve(request)
            complete(tx, request)
            tx.reserve(command(expected_revision=1, request_id="next", intent_id="next", action_id="next"))
        for table in ("intents", "roll_receipts", "events", "command_results"):
            for sql in (f"UPDATE {self.prefix}{table} SET request=request",
                        f"DELETE FROM {self.prefix}{table}"):
                with self.subTest(sql=sql), self.assertRaisesRegex(self.mutation_error, "append-only"):
                    with self.repository.transaction() as tx:
                        tx._db.execute(sql)
        for receipt, key in (("'missing'", "next"), ("NULL", "orphan")):
            with self.assertRaises(self.integrity_error), self.repository.transaction() as tx:
                tx._db.execute(f"""INSERT INTO {self.prefix}events VALUES
                    ('synthetic', 2, 'extra', NULL, {receipt}, '{key}', 0, '{{}}')""")


class SQLiteResults(DeterministicContract, unittest.TestCase):
    integrity_error = mutation_error = sqlite3.IntegrityError

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "synthetic.sqlite"
        self.repository = self.reopen()
        super().setUp()

    def reopen(self):
        return SQLiteRepository(self.path)

    def test_replace_cannot_rewrite_a_committed_result(self):
        with self.repository.transaction() as tx:
            tx.reserve(command())
            tx.commit_event_result(command(), event(command()), RESULT)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                tx._db.execute("""INSERT OR REPLACE INTO command_results
                                  VALUES ('synthetic', 'deterministic-request', '{}')""")
            self.assertEqual(tx.reserve(command()), RESULT)


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"),
                     "disposable PostgreSQL DSN not configured")
class PostgresResults(DisposablePostgres, DeterministicContract, unittest.TestCase):
    prefix = "ttrpg_"

    def setUp(self):
        import psycopg
        self.mutation_error = psycopg.DatabaseError
        self.setup_postgres()
        super().setUp()

    def reopen(self):
        return postgres.PostgresRepository(self.connect, schema=self.schema)

    def race_open(self):
        start = Barrier(3, timeout=10)

        def initialize(_):
            start.wait()
            return self.reopen()

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(initialize, range(3)))

    def test_concurrent_fresh_initialization(self):
        # Reuse the disposable schema fixture's connection and cleanup.
        with self.connect() as db:
            db.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
            db.execute(f'CREATE SCHEMA "{self.schema}"')
        self.race_open()
        with self.reopen().transaction() as tx:
            tx.create_campaign("synthetic")
            tx.reserve(command())
            tx.commit_event_result(command(), event(command()), RESULT)

    def snapshot(self):
        with self.repository.transaction() as tx:
            db = tx._db
            return [list(db.execute(f"SELECT * FROM ttrpg_{table} ORDER BY 1, 2"))
                    for table in ("campaigns", "intents", "roll_receipts", "events", "command_results")]

    def legacy(self, version):
        request = command(action="pf2e.check")
        with self.repository.transaction() as tx:
            tx.reserve(request)
            complete(tx, request)
            db = tx._db
            db.execute("ALTER TABLE ttrpg_events ALTER COLUMN receipt SET NOT NULL")
            db.execute("ALTER TABLE ttrpg_events DROP CONSTRAINT ttrpg_events_campaign_request_fkey")
            if version == 2:
                db.execute("DROP TABLE ttrpg_action_grants")
            db.execute("UPDATE ttrpg_schema_version SET version = %s", (version,))
        return request

    def test_v2_adds_grants_before_nullable_receipts(self):
        self.legacy(2)
        with self.reopen().transaction() as tx:
            self.assertIsNone(tx.action_grant("synthetic", "unused"))
            self.assertEqual(tx.campaign_revision("synthetic"), 1)

    def test_process_exit_after_version_update_recovers_v3(self):
        self.legacy(3)
        before = self.snapshot()
        child = subprocess.run([
            sys.executable, "-c",
            "from tests.storage.test_deterministic_results import interrupt_migration; interrupt_migration()",
            self.schema,
        ], timeout=20)
        self.assertEqual(child.returncode, 74)
        with self.repository.transaction() as tx:
            self.assertEqual(tx._db.execute("SELECT version FROM ttrpg_schema_version").fetchone(), (3,))
            self.assertEqual(tx._db.execute(
                "SELECT is_nullable FROM information_schema.columns WHERE table_schema = %s "
                "AND table_name = 'ttrpg_events' AND column_name = 'receipt'", (self.schema,),
            ).fetchone(), ("NO",))
        self.assertEqual(self.snapshot(), before)
        self.reopen()
        self.assertEqual(self.snapshot(), before)

    def test_interrupted_v3_upgrade_and_concurrent_restart(self):
        request = self.legacy(3)
        before = self.snapshot()
        migrate = postgres._migrate_v3_to_v4

        def interrupted(db):
            migrate(db)
            self.assertEqual(db.execute("SELECT version FROM ttrpg_schema_version").fetchone(), (4,))
            raise RuntimeError("after version change")

        with patch.object(postgres, "_migrate_v3_to_v4", interrupted):
            with self.assertRaisesRegex(RuntimeError, "after version change"):
                self.reopen()
        with self.repository.transaction() as tx:
            self.assertEqual(tx._db.execute("SELECT version FROM ttrpg_schema_version").fetchone(), (3,))
            self.assertEqual(tx._db.execute(
                "SELECT is_nullable FROM information_schema.columns WHERE table_schema = %s "
                "AND table_name = 'ttrpg_events' AND column_name = 'receipt'", (self.schema,),
            ).fetchone(), ("NO",))
        self.assertEqual(self.snapshot(), before)
        self.race_open()
        self.reopen()
        self.assertEqual(self.snapshot(), before)
        with self.reopen().transaction() as tx:
            self.assertEqual(tx._db.execute("SELECT version FROM ttrpg_schema_version").fetchone(), (4,))
            self.assertEqual(tx.reserve(request), {"receipt_id": "receipt-deterministic-request"})
            self.assertEqual(tx.events("synthetic")[0].visibility, "secret")
            next_cmd = command(expected_revision=1, request_id="next", intent_id="next", action_id="next")
            tx.reserve(next_cmd)
            tx.commit_event_result(next_cmd, event(next_cmd), RESULT | {"revision": 2})
        with self.assertRaisesRegex(self.mutation_error, "append-only"), self.reopen().transaction() as tx:
            tx._db.execute("DELETE FROM ttrpg_events")
