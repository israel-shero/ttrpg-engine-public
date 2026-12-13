"""Synthetic child process for testing exits around the commit boundary."""

import os
import sys
from unittest.mock import patch

from ttrpg_engine.contracts import Visibility
from ttrpg_engine.rulesets.pf2e.actions import SurveyRuling, TrailSurvey
from ttrpg_engine.storage.sqlite import SQLiteRepository, Transaction

path, mode = sys.argv[1:]
survey = TrailSurvey(SQLiteRepository(path))
survey.initialize()
commit = Transaction.commit_outcome


def exit_before_commit(self, *args):
    commit(self, *args)
    os._exit(81)


with patch("ttrpg_engine.randomness.dice.secrets.randbelow", return_value=8):
    if mode == "before":
        with patch.object(Transaction, "commit_outcome", exit_before_commit):
            survey.survey("stable-request", 0, SurveyRuling(15, Visibility.PUBLIC))
    elif mode == "after":
        survey.survey("stable-request", 0, SurveyRuling(15, Visibility.PUBLIC))
        os._exit(82)
    else:
        raise ValueError("unknown crash mode")
