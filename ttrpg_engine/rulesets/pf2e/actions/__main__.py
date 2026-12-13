"""Local GM command for the synthetic trail survey."""

import argparse
import json
from collections.abc import Sequence

from ttrpg_engine.contracts import ContractError, Visibility
from ttrpg_engine.rulesets.pf2e.actions import SurveyRuling, TrailSurvey
from ttrpg_engine.rulesets.pf2e.checks import Modifier
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="SQLite database for the synthetic trail scenario")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--revision", required=True, type=int)
    parser.add_argument("--dc", required=True, type=int)
    parser.add_argument("--visibility", required=True, choices=[v.value for v in Visibility])
    parser.add_argument("--circumstance", type=int)
    parser.add_argument("--reason")
    args = parser.parse_args(argv)
    if (args.circumstance is None) != (args.reason is None):
        parser.error("--circumstance and --reason must be supplied together")
    try:
        modifier = None
        if args.circumstance is not None:
            modifier = Modifier(args.reason, args.circumstance, "circumstance",
                                "bonus" if args.circumstance >= 0 else "penalty")
        ruling = SurveyRuling(args.dc, Visibility(args.visibility), modifier)
        scenario = TrailSurvey(SQLiteRepository(args.database))
        scenario.initialize()
        result = scenario.survey(args.request_id, args.revision, ruling)
        snapshot = scenario.replay()
    except (ContractError, StorageError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps({"result": result, "surveys_remaining": snapshot.state["surveys_remaining"],
                      "revision": snapshot.sequence, "checksum": snapshot.checksum}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
