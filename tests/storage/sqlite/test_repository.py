import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ttrpg_engine.contracts import Command, ContractError, ErrorCode
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.rolls import RollStore
from ttrpg_engine.storage import sqlite
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError


def command(**changes):
    return Command.from_mapping({
        "schema_version": 1, "campaign_id": "synthetic", "request_id": "req-1",
        "intent_id": "intent-1", "action_id": "slot-1", "expected_revision": 0,
        "action": "pf2e.check", "actor_id": "actor-1", "target_id": None,
        "rules_version": "v1", "visibility": "public", "parameters": {},
    } | changes)


def event(cmd, *, event_id="event-1", receipt_id="receipt-1"):
    return EventEnvelope(
        1, event_id, cmd.campaign_id, cmd.expected_revision + 1, None, cmd.actor_id,
        cmd.rules_version, 0, cmd.visibility, receipt_id, "check", {}, "Synthetic rules",
    )


def interrupt_migration():
    # Exit without a context-manager unwind after the real table replacement.
    install = sqlite._install_append_only_triggers

    def stop(db):
        install(db)
        os._exit(73)

    with patch.object(sqlite, "_install_append_only_triggers", stop):
        SQLiteRepository(sys.argv[1])


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "engine.sqlite"
        self.store = SQLiteRepository(self.path)
        with self.store.transaction() as tx:
            tx.create_campaign("synthetic")

    def test_reopen_retry_conflicts_and_backup(self):
        cmd = command()
        recorded = event(cmd)
        with self.store.transaction() as tx:
            self.assertIsNone(tx.reserve(cmd))
            tx.commit_outcome(cmd, recorded, {"die": 11}, {"degree": "success"})
        copy = self.path.with_name("backup.sqlite")
        self.store.backup(copy)
        if os.name == 'posix':
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)
            self.assertEqual(copy.stat().st_mode & 0o077, 0)
        with self.assertRaises(FileExistsError):
            self.store.backup(copy)
        for path in (self.path, copy):
            with self.subTest(path=path), SQLiteRepository(path).transaction() as tx:
                self.assertEqual(tx.campaign_revision("synthetic"), 1)
                self.assertEqual(tx.events("synthetic"), (recorded,))
                self.assertEqual(tx.receipt("synthetic", "receipt-1"), {"die": 11})
                self.assertEqual(tx.reserve(cmd), {"degree": "success"})
                for other, code in (
                    (command(parameters={"different": True}), ErrorCode.REQUEST_CONFLICT),
                    (command(request_id="req-2", expected_revision=1), ErrorCode.ACTION_CONFLICT),
                    (command(request_id="req-2", action_id="slot-2", intent_id="intent-2"),
                     ErrorCode.STALE_REVISION),
                ):
                    with self.assertRaises(ContractError) as error:
                        tx.reserve(other)
                    self.assertEqual(error.exception.code, code)

    def test_same_request_race_resolves_once(self):
        start = Barrier(2, timeout=5)
        cmd = command()

        def resolve():
            start.wait()
            with self.store.transaction() as tx:
                prior = tx.reserve(cmd)
                if prior is not None:
                    return prior, False
                result = {"degree": "success"}
                tx.commit_outcome(cmd, event(cmd), {"die": 11}, result)
                return result, True

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: resolve(), range(2)))
        self.assertEqual(first[0], second[0])
        self.assertEqual(sum((first[1], second[1])), 1)
        with self.store.transaction() as tx:
            self.assertEqual(tx.campaign_revision("synthetic"), 1)
            self.assertEqual(len(tx.events("synthetic")), 1)

    def test_failed_insert_rolls_back_even_when_caught_inside_transaction(self):
        first = command()
        second = command(request_id="req-2", action_id="slot-2", intent_id="intent-2",
                         expected_revision=1)
        with self.store.transaction() as tx:
            tx.reserve(first)
            tx.commit_outcome(first, event(first), {"die": 11}, {"degree": "success"})
            tx.reserve(second)
            with self.assertRaises(sqlite3.IntegrityError):
                tx.commit_outcome(second, event(second, receipt_id="receipt-2"), {}, {})
            self.assertEqual(tx.campaign_revision("synthetic"), 1)
            self.assertIsNone(tx.receipt("synthetic", "receipt-2"))
            with self.assertRaises(sqlite3.IntegrityError):
                tx.commit_outcome(second, event(second, event_id="event-2"), {}, {})
            self.assertEqual(tx.campaign_revision("synthetic"), 1)
            tx.commit_outcome(second, event(second, event_id="event-2", receipt_id="receipt-2"),
                              {"die": 5}, {"degree": "failure"})

    def test_failed_outer_transaction_drops_reservation_and_outcome(self):
        cmd = command()
        with self.assertRaisesRegex(RuntimeError, "synthetic"):
            with self.store.transaction() as tx:
                tx.reserve(cmd)
                tx.commit_outcome(cmd, event(cmd), {"die": 11}, {})
                raise RuntimeError("synthetic")
        with self.store.transaction() as tx:
            self.assertEqual(tx.campaign_revision("synthetic"), 0)
            self.assertEqual(tx.events("synthetic"), ())
            self.assertIsNone(tx.receipt("synthetic", "receipt-1"))
            self.assertIsNone(tx.reserve(command(request_id="req-2")))

    def test_outcome_requires_matching_reservation_and_campaign(self):
        cmd = command()
        with self.store.transaction() as tx:
            with self.assertRaises(StorageError):
                tx.commit_outcome(cmd, event(cmd), {}, {})
            tx.reserve(cmd)
            with self.assertRaises(StorageError):
                tx.commit_outcome(cmd, replace(event(cmd), campaign_id="other"), {}, {})
            with self.assertRaises(sqlite3.IntegrityError):
                tx.commit_outcome(cmd, replace(event(cmd), causation_id="missing"), {}, {})
            self.assertEqual(tx.campaign_revision("synthetic"), 0)

    def test_repeatable_legacy_upgrade_keeps_history_separate(self):
        legacy = self.path.with_name("legacy.sqlite")
        archived = RollStore(legacy).resolve(
            campaign="synthetic", request_id="archive-1", actor="actor-1",
            purpose="synthetic check", modifier=1, dc=10, visibility="public",
        )
        for _ in range(2):
            with SQLiteRepository(legacy).transaction() as tx:
                self.assertIsNone(tx.receipt("synthetic", archived["receipt_id"]))
                self.assertEqual(tx.events("synthetic"), ())
            self.assertEqual(RollStore(legacy).public_receipts("synthetic"), [archived])

    def legacy(self, version):
        legacy = self.path.with_name(f"v{version}.sqlite")
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("""CREATE TABLE campaigns (
                id TEXT PRIMARY KEY NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
            )""")
            db.execute("""CREATE TABLE intents (
                campaign TEXT NOT NULL REFERENCES campaigns(id),
                request TEXT NOT NULL,
                intent TEXT NOT NULL,
                action TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                command_json TEXT NOT NULL,
                PRIMARY KEY (campaign, request),
                UNIQUE (campaign, intent),
                UNIQUE (campaign, action)
            )""")
            db.execute("""CREATE TABLE roll_receipts (
                campaign TEXT NOT NULL, receipt TEXT NOT NULL, request TEXT NOT NULL,
                payload_json TEXT NOT NULL, PRIMARY KEY (campaign, receipt),
                UNIQUE (campaign, request), UNIQUE (campaign, receipt, request),
                FOREIGN KEY (campaign, request) REFERENCES intents(campaign, request)
            )""")
            db.execute("""CREATE TABLE events (
                campaign TEXT NOT NULL, sequence INTEGER NOT NULL CHECK (sequence > 0),
                event TEXT NOT NULL UNIQUE, cause TEXT, receipt TEXT NOT NULL,
                request TEXT NOT NULL, world_time INTEGER NOT NULL CHECK (world_time >= 0),
                envelope_json TEXT NOT NULL, PRIMARY KEY (campaign, sequence),
                UNIQUE (campaign, event), UNIQUE (campaign, request), UNIQUE (campaign, receipt),
                FOREIGN KEY (campaign, cause) REFERENCES events(campaign, event),
                FOREIGN KEY (campaign, receipt, request)
                    REFERENCES roll_receipts(campaign, receipt, request)
            )""")
            db.execute("""CREATE TABLE command_results (
                campaign TEXT NOT NULL, request TEXT NOT NULL, result_json TEXT NOT NULL,
                PRIMARY KEY (campaign, request),
                FOREIGN KEY (campaign, request) REFERENCES events(campaign, request)
            )""")
            if version == 2:
                db.execute(sqlite._GRANT_SCHEMA)
            db.execute("CREATE INDEX by_world_time ON events(world_time)")
            db.execute("CREATE VIEW event_log AS SELECT event FROM events")
            db.execute("""CREATE TRIGGER require_event BEFORE INSERT ON command_results
                          WHEN NOT EXISTS (SELECT 1 FROM events WHERE request = NEW.request)
                          BEGIN SELECT RAISE(ABORT, 'missing event'); END""")
            db.execute("""CREATE TRIGGER preserve_event BEFORE DELETE ON events
                          BEGIN SELECT RAISE(ABORT, 'protected'); END""")
            db.execute(f"PRAGMA application_id = {sqlite._APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {version}")
            tx = sqlite.Transaction(db)
            tx.create_campaign("synthetic")
            first = command()
            second = command(request_id="req-2", intent_id="intent-2", action_id="slot-2",
                             expected_revision=1, visibility="secret")
            for cmd, entry in (
                (first, event(first)),
                (second, replace(event(second, event_id="event-2", receipt_id="receipt-2"),
                                 causation_id="event-1")),
            ):
                tx.reserve(cmd)
                tx.commit_outcome(cmd, entry, {"die": 11}, {"degree": "success"})
        return legacy

    def history(self, path):
        with closing(sqlite3.connect(path)) as db:
            return [db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                    for table in ("campaigns", "intents", "roll_receipts", "events", "command_results")]

    def test_concurrent_initialization_and_repeated_reopen(self):
        for version in (0, 1, 2):
            with self.subTest(version=version):
                path = self.legacy(version) if version else self.path.with_name("fresh.sqlite")
                before = self.history(path) if version else None
                start = Barrier(4, timeout=10)

                def initialize(_):
                    start.wait()
                    return SQLiteRepository(path)

                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(initialize, range(4)))
                if version:
                    self.assertEqual(self.history(path), before)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                    schema = db.execute("PRAGMA schema_version").fetchone()
                    if version:
                        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
                        self.assertTrue({"preserve_event", "by_world_time", "require_event"} <= names)
                        self.assertEqual(db.execute("SELECT count(*) FROM event_log").fetchone(), (2,))
                    for _ in range(3):
                        store = SQLiteRepository(path)
                    self.assertEqual(db.execute("PRAGMA schema_version").fetchone(), schema)
                with store.transaction() as tx:
                    if version:
                        self.assertEqual(tx.reserve(command()), {"degree": "success"})
                        self.assertIsNone(tx.action_grant("synthetic", "slot-1"))
                    else:
                        tx.create_campaign("synthetic")
                    cmd = command(request_id="new", intent_id="new", action_id="new",
                                  action="inventory.apply", expected_revision=2 if version else 0)
                    tx.reserve(cmd)
                    tx.commit_event_result(cmd, replace(event(cmd, event_id="new", receipt_id=None),
                                                       event_type="inventory.updated"),
                                           {"status": "committed"})

    def test_interrupted_upgrade_restores_schema_and_history(self):
        legacy = self.legacy(2)
        before = self.history(legacy)
        with closing(sqlite3.connect(legacy)) as db:
            schema = db.execute("SELECT * FROM sqlite_master").fetchall()
        with patch.object(sqlite, "_install_append_only_triggers",
                          side_effect=RuntimeError("after table replacement")):
            with self.assertRaisesRegex(RuntimeError, "after table replacement"):
                SQLiteRepository(legacy)
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT * FROM sqlite_master").fetchall(), schema)
        self.assertEqual(self.history(legacy), before)
        SQLiteRepository(legacy)
        self.assertEqual(self.history(legacy), before)

    def test_process_exit_mid_conversion_recovers_original_file(self):
        legacy = self.legacy(2)
        before = self.history(legacy)
        child = subprocess.run([
            sys.executable, "-c",
            "from tests.storage.sqlite.test_repository import interrupt_migration; interrupt_migration()",
            str(legacy),
        ], timeout=20)
        self.assertEqual(child.returncode, 73)
        self.assertEqual(self.history(legacy), before)
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        SQLiteRepository(legacy)
        self.assertEqual(self.history(legacy), before)

    def test_invalid_legacy_foreign_key_aborts_before_version_change(self):
        legacy = self.legacy(2)
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("UPDATE events SET receipt = 'missing' WHERE sequence = 1")
        before = self.history(legacy)
        with self.assertRaisesRegex(StorageError, "foreign key"):
            SQLiteRepository(legacy)
        self.assertEqual(self.history(legacy), before)
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT [notnull] FROM pragma_table_info('events') "
                                        "WHERE name='receipt'").fetchone(), (1,))

    def test_rejects_unknown_schema_without_altering_it(self):
        unknown = self.path.with_name("unknown.sqlite")
        with closing(sqlite3.connect(unknown)) as db, db:
            db.execute("CREATE TABLE other (value TEXT)")
        with self.assertRaisesRegex(StorageError, "unrecognized"):
            SQLiteRepository(unknown)
        with closing(sqlite3.connect(unknown)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
            db.execute("PRAGMA user_version = 999")
        with self.assertRaisesRegex(StorageError, "unsupported"):
            SQLiteRepository(unknown)
