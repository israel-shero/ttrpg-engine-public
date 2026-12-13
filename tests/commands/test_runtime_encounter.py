"""The runtime encounter shares exploration's campaign, history and command ledger."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.commands.test_persistent_service import RANDOM
from tests.storage.postgres.test_parity import DisposablePostgres
from ttrpg_engine.combat.encounter import Operation, Participant, prepare_transition, start_encounter
from ttrpg_engine.combat.runtime_encounter import RuntimeEncounterService
from ttrpg_engine.commands import ActorAccess, CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants
from ttrpg_engine.contracts import ContractError, Role, Visibility
from ttrpg_engine.operations.runtime_gateway import ACTOR, CAMPAIGN, GM, PLAYER, _Directory, _POLICY
from ttrpg_engine.operations.staging_rehearsal import _command
from ttrpg_engine.security import CampaignAuthorization
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository


class ExplorationContinuityTests(unittest.TestCase):
    def prepare_repository(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reopen = lambda: SQLiteRepository(Path(folder.name) / "runtime.sqlite")

    def setUp(self):
        self.prepare_repository()
        self.repository = self.reopen()
        with self.repository.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        directory = _Directory()
        auth = CampaignAuthorization(directory, token_key=bytes(range(32)))
        self.gm, directory.active = auth.issue(GM)
        self.service = RuntimeEncounterService(
            self.repository, auth, campaign_id=CAMPAIGN, window_key=bytes(range(32, 64)),
        )

    def issue(self, target, revision):
        check = _command(target, "pf2e.check", revision, campaign=CAMPAIGN, actor=ACTOR,
                         target=target, visibility=Visibility.PUBLIC)
        grants = DurableCheckGrants(self.repository)
        grants.issue_runtime(check, _POLICY, ActorAccess(CAMPAIGN, GM, Role.TRUSTED_GM),
                             dc=15, modifier=4, cost=1)
        self.assertEqual(grants.current_runtime(CAMPAIGN), check)
        return check

    def resolve(self, check):
        grants = DurableCheckGrants(self.repository)
        resolve = check_handler(CommandService(self.repository), grants.lookup)
        return resolve(check, ActorAccess(CAMPAIGN, PLAYER, Role.PLAYER))

    def test_preissued_window_cannot_displace_an_outstanding_exploration_check(self):
        window = self.service.window(self.gm)
        self.assertIsNotNone(window)
        check = self.issue("trail", 0)
        with patch(RANDOM) as draw:
            with self.assertRaises(ContractError):
                self.service.execute(self.gm, request_id="begin", window=window, action="start")
            draw.assert_not_called()
        self.assertEqual(DurableCheckGrants(self.reopen()).current_runtime(CAMPAIGN), check)
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
            self.assertEqual(tx.events(CAMPAIGN), ())

    def test_finished_earlier_encounter_preserves_receipt_and_allows_duel(self):
        access = ActorAccess(CAMPAIGN, GM, Role.TRUSTED_GM)
        start = _command("earlier", Operation.START, 0, actor=GM, campaign=CAMPAIGN, encounter_id="old")
        roster = (Participant("historical", 1),)
        with patch(RANDOM, return_value=7):
            result = start_encounter(self.repository, start, access, roster)
        with self.assertRaises(ContractError):
            self.service.window(self.gm)
        end = _command("close", Operation.END, 1, actor=GM, campaign=CAMPAIGN, encounter_id="old")
        with self.repository.transaction() as tx:
            original, = tx.events(CAMPAIGN)
            receipt = tx.receipt(CAMPAIGN, original.receipt_id)
            event = prepare_transition(end, access, (original,)).event
            tx.reserve(end)
            tx.commit_event_result(end, event, {"status": "committed", "event_id": event.event_id})
        with patch(RANDOM, side_effect=[13, 3]) as draw:
            self.service.execute(self.gm, request_id="duel", window=self.service.window(self.gm),
                                 action="start")
            self.assertEqual(start_encounter(self.reopen(), start, access, roster), result)
            self.assertEqual(draw.call_count, 2)
        with self.reopen().transaction() as tx:
            self.assertEqual(tx.events(CAMPAIGN)[:2], (original, event))
            self.assertEqual(tx.receipt(CAMPAIGN, original.receipt_id), receipt)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 3)

    def test_exploration_retries_and_new_checks_share_one_continuous_history(self):
        check = self.issue("trail", 0)
        with patch(RANDOM, return_value=8) as draw:
            result = self.resolve(check)
            draw.assert_called_once_with(20)
        with self.repository.transaction() as tx:
            original, = tx.events(CAMPAIGN)
            receipt = tx.receipt(CAMPAIGN, original.receipt_id)
            self.assertIsNotNone(receipt)
            record = tx.completed_command(CAMPAIGN, check.request_id)
            self.assertEqual(record["result"]["receipt_id"], original.receipt_id)

        with patch(RANDOM, side_effect=[12, 4]):
            self.service.execute(self.gm, request_id="begin", window=self.service.window(self.gm),
                                 action="start")
        with patch(RANDOM) as draw:
            self.service.execute(self.gm, request_id="finish", window=self.service.window(self.gm),
                                 action="conclude")
            self.repository = self.reopen()
            self.assertEqual(self.resolve(check), result)
            draw.assert_not_called()
        with patch(RANDOM, return_value=5) as draw:
            self.assertEqual(self.resolve(self.issue("ruins", 3)), {"status": "committed"})
            draw.assert_called_once_with(20)
        with self.repository.transaction() as tx:
            events = tx.events(CAMPAIGN)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 4)
            self.assertEqual([event.sequence for event in events], [1, 2, 3, 4])
            self.assertEqual(events[0], original)
            self.assertEqual(tx.receipt(CAMPAIGN, original.receipt_id), receipt)
            self.assertEqual(tx.completed_command(CAMPAIGN, check.request_id), record)
            checks = [event for event in events if event.event_type == "check.resolved"]
            self.assertEqual(checks, [original, events[-1]])
            self.assertEqual(sum(event.payload["action_cost"] for event in checks), 2)
            self.assertNotEqual(events[-1].receipt_id, original.receipt_id)
            self.assertIsNotNone(tx.receipt(CAMPAIGN, events[-1].receipt_id))


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "requires disposable PostgreSQL")
class PostgresExplorationContinuityTests(DisposablePostgres, ExplorationContinuityTests):
    def prepare_repository(self):
        self.setup_postgres()
        self.reopen = lambda: PostgresRepository(self.connect, schema=self.schema, migrate=False)
