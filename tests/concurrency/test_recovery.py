import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ttrpg_engine.commands import ActorAccess, CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.rulesets.pf2e.actions import CAMPAIGN, SurveyRuling, TrailSurvey
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError
from tests.concurrency.interruption import run_gated_processes

ROOT = Path(__file__).resolve().parents[2]
RULE = SurveyRuling(15, Visibility.PUBLIC)
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"
RUNTIME_CAMPAIGN = "synthetic-runtime-recovery"


def runtime_command(request: str = "recovery-request", revision: int = 0) -> Command:
    return Command.from_mapping({
        "schema_version": 1,
        "campaign_id": RUNTIME_CAMPAIGN,
        "request_id": request,
        "intent_id": "runtime-recovery-intent",
        "action_id": "runtime-recovery-action",
        "expected_revision": revision,
        "action": "pf2e.check",
        "actor_id": "runtime-scout",
        "target_id": "crossing",
        "rules_version": PF2E_REMASTER_RULES_VERSION,
        "visibility": "public",
        "parameters": {},
    })


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "synthetic.sqlite"

    def survey(self, path=None):
        trail = TrailSurvey(SQLiteRepository(path or self.path))
        trail.initialize()
        return trail

    def crash(self, mode, expected_code):
        completed = subprocess.run(
            [sys.executable, "-m", "concurrency.crash_worker", str(self.path), mode],
            cwd=ROOT, env=os.environ | {"PYTHONPATH": str(ROOT / "tests")},
            capture_output=True, timeout=20, check=False,
        )
        self.assertEqual(completed.returncode, expected_code, completed.stderr.decode())
        self.assertEqual(completed.stdout, b"")

    def crash_runtime(self, mode, expected_code):
        completed = subprocess.run(
            [sys.executable, "-m", "concurrency.runtime_crash_worker", str(self.path), mode],
            cwd=ROOT, env=os.environ | {"PYTHONPATH": str(ROOT / "tests")},
            capture_output=True, timeout=20, check=False,
        )
        self.assertEqual(completed.returncode, expected_code, completed.stderr.decode())
        self.assertEqual(completed.stdout, b"")

    def runtime_fixture(self):
        repository = SQLiteRepository(self.path)
        try:
            with repository.transaction() as tx:
                tx.campaign_revision(RUNTIME_CAMPAIGN)
        except StorageError:
            with repository.transaction() as tx:
                tx.create_campaign(RUNTIME_CAMPAIGN)
        policy = RuntimeCheckPolicy(
            "runtime-player",
            frozenset({"crossing"}),
            frozenset({4}),
            1,
        )
        grants = DurableCheckGrants(repository)
        gm = ActorAccess(RUNTIME_CAMPAIGN, "runtime-gm", Role.TRUSTED_GM)
        player = ActorAccess(RUNTIME_CAMPAIGN, "runtime-player", Role.PLAYER)
        return repository, grants, policy, gm, player

    def runtime_snapshot(self, repository):
        with repository.transaction() as tx:
            return {
                "revision": tx.campaign_revision(RUNTIME_CAMPAIGN),
                "grant": tx.action_grant(RUNTIME_CAMPAIGN, "runtime-recovery-action"),
                "current_grant": tx.current_runtime_grant(RUNTIME_CAMPAIGN),
                "intent_count": tx._db.execute(
                    "SELECT COUNT(*) FROM intents WHERE campaign = ?", (RUNTIME_CAMPAIGN,),
                ).fetchone()[0],
                "intent_records": tx._db.execute(
                    "SELECT request, intent, action, payload_hash, command_json "
                    "FROM intents WHERE campaign = ? ORDER BY request",
                    (RUNTIME_CAMPAIGN,),
                ).fetchall(),
                "receipt_count": tx._db.execute(
                    "SELECT COUNT(*) FROM roll_receipts WHERE campaign = ?", (RUNTIME_CAMPAIGN,),
                ).fetchone()[0],
                "event_count": tx._db.execute(
                    "SELECT COUNT(*) FROM events WHERE campaign = ?", (RUNTIME_CAMPAIGN,),
                ).fetchone()[0],
                "result_count": tx._db.execute(
                    "SELECT COUNT(*) FROM command_results WHERE campaign = ?", (RUNTIME_CAMPAIGN,),
                ).fetchone()[0],
                "receipt_records": tx._db.execute(
                    "SELECT receipt, payload_json FROM roll_receipts WHERE campaign = ? ORDER BY receipt",
                    (RUNTIME_CAMPAIGN,),
                ).fetchall(),
                "result_records": tx._db.execute(
                    "SELECT request, result_json FROM command_results WHERE campaign = ? ORDER BY request",
                    (RUNTIME_CAMPAIGN,),
                ).fetchall(),
                "events": tx.events(RUNTIME_CAMPAIGN),
            }

    def test_runtime_grant_crashes_roll_back_until_committed(self):
        for mode, code in (
            ("grant_before_reservation", 90),
            ("grant_during_persistence", 91),
        ):
            with self.subTest(mode=mode):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                self.path = Path(temporary.name) / "synthetic.sqlite"
                self.crash_runtime(mode, code)
                repository, grants, policy, gm, player = self.runtime_fixture()
                snapshot = self.runtime_snapshot(repository)
                with patch(RANDOM) as draw:
                    self.assertIsNone(grants.current_runtime(RUNTIME_CAMPAIGN))
                    draw.assert_not_called()
                self.assertEqual(snapshot["revision"], 0)
                self.assertIsNone(snapshot["grant"])
                self.assertEqual(snapshot["intent_count"], 0)
                self.assertEqual(snapshot["intent_records"], [])
                self.assertEqual(snapshot["receipt_count"], 0)
                self.assertEqual(snapshot["event_count"], 0)
                self.assertEqual(snapshot["result_count"], 0)
                self.assertEqual(snapshot["receipt_records"], [])
                self.assertEqual(snapshot["result_records"], [])
                self.assertEqual(snapshot["events"], ())
                with patch(RANDOM, return_value=12) as draw:
                    declared = runtime_command()
                    grants.issue_runtime(declared, policy, gm, dc=15, modifier=4, cost=1)
                    result = check_handler(CommandService(repository), grants.lookup)(declared, player)
                    self.assertEqual(result["status"], "committed")
                    draw.assert_called_once_with(20)
                recovered = self.runtime_snapshot(repository)
                self.assertEqual(recovered["revision"], 1)
                self.assertEqual(recovered["intent_count"], 1)
                self.assertEqual(recovered["intent_records"][0][0], declared.request_id)
                self.assertEqual(recovered["receipt_count"], 1)
                self.assertEqual(recovered["event_count"], 1)
                self.assertEqual(recovered["result_count"], 1)
                self.assertEqual(recovered["events"][0].payload["action_cost"], 1)

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "synthetic.sqlite"
        self.crash_runtime("grant_after_commit", 92)
        repository, grants, policy, gm, player = self.runtime_fixture()
        declared = runtime_command()
        committed_grant = self.runtime_snapshot(repository)["grant"]
        self.assertIsNotNone(committed_grant)
        self.assertEqual(committed_grant["command"], declared.to_mapping())
        self.assertEqual(committed_grant["runtime_issuer"], "runtime-gm")
        with patch(RANDOM) as draw:
            grants.issue_runtime(declared, policy, gm, dc=15, modifier=4, cost=1)
            reopened = SQLiteRepository(self.path)
            reopened_grants = DurableCheckGrants(reopened)
            self.assertEqual(reopened_grants.current_runtime(RUNTIME_CAMPAIGN), declared)
            draw.assert_not_called()
        with patch(RANDOM, return_value=12) as draw:
            resolve = check_handler(CommandService(reopened), reopened_grants.lookup)
            self.assertEqual(resolve(declared, player)["status"], "committed")
            self.assertEqual(resolve(declared, player)["status"], "committed")
            draw.assert_called_once_with(20)
        snapshot = self.runtime_snapshot(reopened)
        self.assertEqual(snapshot["revision"], 1)
        self.assertEqual(snapshot["intent_count"], 1)
        self.assertEqual(snapshot["receipt_count"], 1)
        self.assertEqual(snapshot["event_count"], 1)
        self.assertEqual(snapshot["result_count"], 1)
        self.assertEqual(len(snapshot["receipt_records"]), 1)
        self.assertEqual(len(snapshot["result_records"]), 1)
        self.assertEqual(snapshot["events"][0].payload["action_cost"], 1)
        self.assertEqual(committed_grant["runtime_issuer"], "runtime-gm")

    def test_runtime_resolution_crashes_leave_exact_retry_uncommitted(self):
        for mode, code in (
            ("resolution_before_reservation", 93),
            ("resolution_after_reservation", 94),
            ("resolution_after_rng", 95),
            ("resolution_during_persistence", 96),
            ("resolution_mid_persistence", 98),
        ):
            with self.subTest(mode=mode):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                self.path = Path(temporary.name) / "synthetic.sqlite"
                self.crash_runtime(mode, code)
                repository, grants, policy, gm, player = self.runtime_fixture()
                declared = runtime_command()
                self.assertIsNotNone(grants.lookup(declared))
                snapshot = self.runtime_snapshot(repository)
                self.assertEqual(snapshot["revision"], 0)
                self.assertEqual(snapshot["current_grant"]["runtime_issuer"], "runtime-gm")
                self.assertEqual(snapshot["intent_count"], 0)
                self.assertEqual(snapshot["intent_records"], [])
                self.assertEqual(snapshot["receipt_count"], 0)
                self.assertEqual(snapshot["event_count"], 0)
                self.assertEqual(snapshot["result_count"], 0)
                self.assertEqual(snapshot["events"], ())
                with patch(RANDOM, return_value=12) as draw:
                    resolve = check_handler(CommandService(repository), grants.lookup)
                    first = resolve(declared, player)
                    second = resolve(declared, player)
                    self.assertEqual(first, second)
                    draw.assert_called_once_with(20)
                recovered = self.runtime_snapshot(repository)
                self.assertEqual(recovered["revision"], 1)
                self.assertEqual(recovered["intent_count"], 1)
                self.assertEqual(recovered["intent_records"][0][0], declared.request_id)
                self.assertEqual(recovered["receipt_count"], 1)
                self.assertEqual(recovered["event_count"], 1)
                self.assertEqual(recovered["result_count"], 1)
                self.assertEqual(len(recovered["receipt_records"]), 1)
                self.assertEqual(len(recovered["result_records"]), 1)
                self.assertEqual(recovered["events"][0].payload["action_cost"], 1)

    def test_committed_runtime_resolution_is_exact_after_process_exit(self):
        self.crash_runtime("resolution_after_commit", 97)
        repository, grants, policy, gm, player = self.runtime_fixture()
        declared = runtime_command()
        with repository.transaction() as tx:
            event = tx.events(RUNTIME_CAMPAIGN)[0]
            event_receipt_id = event.receipt_id
            if event_receipt_id is None:
                self.fail("committed event is missing its receipt identity")
            committed_receipt = tx.receipt(RUNTIME_CAMPAIGN, event_receipt_id)
            if committed_receipt is None:
                self.fail("committed receipt is missing from durable storage")
            self.assertEqual(tx.campaign_revision(RUNTIME_CAMPAIGN), 1)
        before_replay = self.runtime_snapshot(repository)
        with patch(RANDOM) as draw:
            resolve = check_handler(CommandService(repository), grants.lookup)
            first = resolve(declared, player)
            second = resolve(declared, player)
            self.assertEqual(first, second)
            draw.assert_not_called()
        reopened = SQLiteRepository(self.path)
        reopened_grants = DurableCheckGrants(reopened)
        with reopened.transaction() as tx:
            event = tx.events(RUNTIME_CAMPAIGN)[0]
            event_receipt_id = event.receipt_id
            if event_receipt_id is None:
                self.fail("committed event is missing its receipt identity")
            self.assertEqual(tx.receipt(RUNTIME_CAMPAIGN, event_receipt_id), committed_receipt)
            self.assertEqual(len(tx.events(RUNTIME_CAMPAIGN)), 1)
            gm_view = CampaignViews(
                ViewAccess(RUNTIME_CAMPAIGN, Role.TRUSTED_GM),
                tx.events(RUNTIME_CAMPAIGN),
                public_id_key=bytes(range(32)),
            )
            player_view = CampaignViews(
                ViewAccess(RUNTIME_CAMPAIGN, Role.PLAYER),
                tx.events(RUNTIME_CAMPAIGN),
                public_id_key=bytes(range(32)),
            )
            self.assertEqual(gm_view.gm_state()["revision"], 1)
            self.assertEqual(len(player_view.public_events()["events"]), 1)
            self.assertNotIn("raw_draws", player_view.public_events())
            public_id = player_view.public_events()["events"][0]["receipt"]
            public_receipt = player_view.public_receipt(
                public_id,
                read_receipt=lambda receipt_id: tx.receipt(RUNTIME_CAMPAIGN, receipt_id),
            )
            if public_receipt is None:
                self.fail("public projection did not resolve the committed receipt")
            self.assertEqual(
                public_receipt["degree"], committed_receipt["check"]["final_degree"],
            )
            gm_receipt = gm_view.gm_receipt(
                event_receipt_id,
                {(RUNTIME_CAMPAIGN, event_receipt_id): committed_receipt},
            )
            self.assertEqual(gm_receipt["receipt"]["check"]["raw_draws"], [9])
        self.assertIsNone(reopened_grants.current_runtime(RUNTIME_CAMPAIGN, public_only=True))
        after_replay = self.runtime_snapshot(reopened)
        self.assertEqual(after_replay["events"], before_replay["events"])
        self.assertEqual(after_replay["intent_records"], before_replay["intent_records"])
        self.assertEqual(after_replay["receipt_records"], before_replay["receipt_records"])
        self.assertEqual(after_replay["result_records"], before_replay["result_records"])

    def test_concurrent_runtime_resolution_across_processes_draws_once(self):
        repository, grants, policy, gm, player = self.runtime_fixture()
        declared = runtime_command()
        with patch(RANDOM) as draw:
            grants.issue_runtime(declared, policy, gm, dc=15, modifier=4, cost=1)
            draw.assert_not_called()
        command = [
            sys.executable, "-m", "concurrency.runtime_crash_worker",
            str(self.path), "resolve_concurrently",
        ]
        results = run_gated_processes(
            command, count=2, cwd=ROOT,
            env=os.environ | {"PYTHONPATH": str(ROOT / "tests")},
        )
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        outcomes = [json.loads(result.stdout) for result in results]
        public_ids = {result["public_receipt_id"] for result in outcomes}
        self.assertEqual(len(public_ids), 1)
        public_receipt_id = next(iter(public_ids))
        self.assertTrue(public_receipt_id)
        self.assertEqual(sum(result["rng_calls"] for result in outcomes), 1)
        self.assertTrue(all(result["result"] == {"status": "committed"} for result in outcomes))
        snapshot = self.runtime_snapshot(repository)
        self.assertEqual(snapshot["revision"], 1)
        self.assertEqual(snapshot["intent_count"], 1)
        self.assertEqual(snapshot["intent_records"][0][0], declared.request_id)
        self.assertEqual(snapshot["receipt_count"], 1)
        self.assertEqual(snapshot["event_count"], 1)
        self.assertEqual(snapshot["result_count"], 1)
        self.assertEqual(len(snapshot["receipt_records"]), 1)
        self.assertEqual(len(snapshot["result_records"]), 1)
        event = snapshot["events"][0]
        self.assertEqual(event.payload["action_cost"], 1)
        with repository.transaction() as tx:
            receipt = tx.receipt(RUNTIME_CAMPAIGN, event.receipt_id)
            cached = tx._db.execute(
                "SELECT result_json FROM command_results WHERE campaign = ? AND request = ?",
                (RUNTIME_CAMPAIGN, declared.request_id),
            ).fetchone()[0]
            cached_result = json.loads(cached)
            self.assertEqual(cached_result["receipt_id"], event.receipt_id)
            view = CampaignViews(
                ViewAccess(RUNTIME_CAMPAIGN, Role.PLAYER),
                (event,),
                public_id_key=bytes(range(32)),
            )
            public_receipt = view.public_receipt(
                public_receipt_id,
                read_receipt=lambda receipt_id: tx.receipt(RUNTIME_CAMPAIGN, receipt_id),
            )
            self.assertEqual(public_receipt["id"], public_receipt_id)
            self.assertIn("degree", public_receipt)
            self.assertNotIn("raw_draws", public_receipt)
            gm_view = CampaignViews(
                ViewAccess(RUNTIME_CAMPAIGN, Role.TRUSTED_GM),
                (event,),
                public_id_key=bytes(range(32)),
            )
            self.assertEqual(
                gm_view.gm_receipt(event.receipt_id, {(RUNTIME_CAMPAIGN, event.receipt_id): receipt})["id"],
                event.receipt_id,
            )
        before_replay = self.runtime_snapshot(repository)
        replay_results = run_gated_processes(
            [
                sys.executable, "-m", "concurrency.runtime_crash_worker",
                str(self.path), "replay_concurrently",
            ],
            count=2,
            cwd=ROOT,
            env=os.environ | {"PYTHONPATH": str(ROOT / "tests")},
        )
        for result in replay_results:
            self.assertEqual(result.returncode, 0, result.stderr)
        replays = [json.loads(result.stdout) for result in replay_results]
        replay_public_ids = {result["public_receipt_id"] for result in replays}
        self.assertEqual(replay_public_ids, {public_receipt_id})
        self.assertEqual(sum(result["rng_calls"] for result in replays), 0)
        self.assertTrue(all(result["result"] == {"status": "committed"} for result in replays))
        after_replay = self.runtime_snapshot(repository)
        self.assertEqual(after_replay["revision"], before_replay["revision"])
        self.assertEqual(after_replay["intent_records"], before_replay["intent_records"])
        self.assertEqual(after_replay["receipt_records"], before_replay["receipt_records"])
        self.assertEqual(after_replay["events"], before_replay["events"])
        self.assertEqual(after_replay["result_records"], before_replay["result_records"])

    def test_process_exit_before_commit_rolls_everything_back(self):
        self.crash("before", 81)
        survey = self.survey()
        self.assertEqual(survey.replay().sequence, 0)
        self.assertEqual(survey.replay().state["surveys_remaining"], 1)
        with patch(RANDOM, return_value=12) as rng:
            survey.survey("stable-request", 0, RULE)
            rng.assert_called_once_with(20)
        self.assertEqual(survey.replay().state["surveys_remaining"], 0)

    def test_lost_response_after_commit_recovers_same_receipt_from_backup(self):
        self.crash("after", 82)
        repository = SQLiteRepository(self.path)
        with repository.transaction() as tx:
            (event,) = tx.events(CAMPAIGN)
            self.assertEqual(tx.receipt(CAMPAIGN, event.receipt_id)["check"]["raw_draws"], [9])
        backup = self.path.with_name("backup.sqlite")
        repository.backup(backup)
        with patch(RANDOM) as rng:
            source, restored = self.survey(), self.survey(backup)
            self.assertEqual(source.replay(), restored.replay())
            original = source.survey("stable-request", 0, RULE)
            self.assertEqual(restored.survey("stable-request", 0, RULE), original)
            self.assertEqual(original["receipt_id"], event.receipt_id)
            rng.assert_not_called()

    def test_two_request_ids_racing_for_one_proposal_only_draw_once(self):
        left, right = self.survey(), self.survey()
        barrier = Barrier(2, timeout=5)

        def resolve(survey, request_id):
            barrier.wait()
            try:
                return survey.survey(request_id, 0, RULE)
            except ContractError as error:
                return error.code

        with patch(RANDOM, return_value=8) as rng, ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(resolve, left, "first")
            second = pool.submit(resolve, right, "second")
            results = [first.result(timeout=15), second.result(timeout=15)]
            self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
            self.assertIn(ErrorCode.STALE_REVISION, results)
            with self.assertRaises(ContractError) as error:
                left.survey("third", 1, RULE)
            self.assertEqual(error.exception.code, ErrorCode.ACTION_CONFLICT)
            rng.assert_called_once_with(20)

    def test_rng_fault_leaves_reopened_database_unresolved(self):
        survey = self.survey()
        with patch(RANDOM, side_effect=OSError("synthetic RNG failure")):
            with self.assertRaisesRegex(OSError, "synthetic RNG failure"):
                survey.survey("stable-request", 0, RULE)
        reopened = self.survey()
        self.assertEqual(reopened.replay().sequence, 0)
        self.assertEqual(reopened.replay().state["surveys_remaining"], 1)
        with patch(RANDOM, return_value=8) as rng:
            reopened.survey("stable-request", 0, RULE)
            rng.assert_called_once_with(20)

    def test_database_failure_after_draw_leaves_no_consumed_action(self):
        survey = self.survey()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER synthetic_failure AFTER INSERT ON command_results
                          BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with patch(RANDOM, return_value=8) as rng:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic failure"):
                survey.survey("stable-request", 0, RULE)
            rng.assert_called_once_with(20)
        with closing(sqlite3.connect(self.path)) as db, db:
            for table in ("intents", "roll_receipts", "events", "command_results"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
            db.execute("DROP TRIGGER synthetic_failure")
        self.assertEqual(survey.replay().sequence, 0)
        with patch(RANDOM, return_value=19):
            self.assertEqual(survey.survey("stable-request", 0, RULE)["status"], "committed")
