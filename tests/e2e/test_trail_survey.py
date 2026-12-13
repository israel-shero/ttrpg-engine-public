import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.contracts import ContractError, ErrorCode, Visibility
from ttrpg_engine.rulesets.pf2e.actions import CAMPAIGN, SurveyRuling, TrailSurvey
from ttrpg_engine.rulesets.pf2e.actions.__main__ import main
from ttrpg_engine.rulesets.pf2e.checks import Modifier
from ttrpg_engine.storage.sqlite import SQLiteRepository

RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"
PUBLIC_KEY = bytes(range(32))


class TrailSurveyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "synthetic.sqlite"
        self.repository = SQLiteRepository(self.path)
        self.survey = TrailSurvey(self.repository)
        self.survey.initialize()

    def test_public_action_spends_budget_and_recovers_without_a_draw(self):
        ruling = SurveyRuling(17, Visibility.PUBLIC, Modifier("clear tracks", 2, "circumstance", "bonus"))
        before = self.survey.replay()
        self.assertEqual(before.state["surveys_remaining"], 1)
        with patch(RANDOM, return_value=8) as rng:
            result = self.survey.survey("request-1", 0, ruling)
            rng.assert_called_once_with(20)
        self.assertEqual(result["degree"], "success")
        after = self.survey.replay()
        self.assertEqual(after.state["surveys_remaining"], 0)
        self.assertNotEqual(after.checksum, before.checksum)
        visible = self.survey.player_view(PUBLIC_KEY)
        self.assertEqual([row["kind"] for row in visible["events"]], ["check"])
        self.assertNotIn(result["receipt_id"], json.dumps(visible))
        with self.repository.transaction() as tx:
            receipt = tx.receipt(CAMPAIGN, result["receipt_id"])
            self.assertEqual(receipt["check"]["raw_draws"], [9])
            self.assertEqual(receipt["check"]["breakdown"]["total_modifier"], 8)

        backup = self.path.with_name("restored.sqlite")
        self.repository.backup(backup)
        for path in (self.path, backup):
            with self.subTest(path=path), patch(RANDOM) as rng:
                reopened = TrailSurvey(SQLiteRepository(path))
                reopened.initialize()
                self.assertEqual(reopened.survey("request-1", 0, ruling), result)
                self.assertEqual(reopened.replay(), after)
                self.assertEqual(reopened.player_view(PUBLIC_KEY), visible)
                with self.assertRaises(ContractError) as reused:
                    reopened.survey("request-2", 1, ruling)
                self.assertEqual(reused.exception.code, ErrorCode.ACTION_CONFLICT)
                with self.assertRaises(ContractError) as modified:
                    reopened.survey("request-1", 0, SurveyRuling(18, Visibility.PUBLIC))
                self.assertEqual(modified.exception.code, ErrorCode.REQUEST_CONFLICT)
                rng.assert_not_called()

    def test_secret_survey_is_invisible_and_failed_rng_leaves_state_unchanged(self):
        ruling = SurveyRuling(13, Visibility.SECRET)
        before = self.survey.replay()
        public_before = self.survey.player_view(PUBLIC_KEY)
        with patch(RANDOM, side_effect=OSError("synthetic fault")), self.assertRaises(OSError):
            self.survey.survey("request-1", 0, ruling)
        self.assertEqual(self.survey.replay(), before)
        with patch(RANDOM, return_value=7):
            result = self.survey.survey("request-1", 0, ruling)
        self.assertEqual(result["status"], "committed")
        self.assertEqual(self.survey.replay().state["surveys_remaining"], 0)
        self.assertEqual(self.survey.player_view(PUBLIC_KEY), public_before)

    def test_gm_cli(self):
        args = [str(self.path), "--request-id", "cli-1", "--revision", "0", "--dc", "15",
                "--visibility", "public", "--circumstance", "2", "--reason", "clear tracks"]
        with patch(RANDOM, return_value=9), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["revision"], 1)
        self.assertEqual(report["surveys_remaining"], 0)

    def test_ruling_requires_circumstance_modifier(self):
        with self.assertRaises(ValueError):
            SurveyRuling(17, Visibility.PUBLIC, Modifier("wrong type", 2, "item", "bonus"))
