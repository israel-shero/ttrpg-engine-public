from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from ttrpg_engine.rulesets.catalog.player_core_2 import PILOTS, coverage


def test_book_report_distinguishes_reference_from_partial_support():
    book = coverage()
    counts = book["discovery_counts"]["counts"]
    assert counts["classes"] == 8
    assert counts["archetypes"] == 43
    assert counts["feat_records"] > 1000
    assert book["complete_pc2_classes"] == book["complete_pc2_archetypes"] == 0
    assert book["reviewed_pc2_feat_count"] == 5
    ids = [f["id"] for pilot in book["pilots"] for f in pilot["reviewed_rules"]]
    assert len(ids) == len(set(ids)) == 5
    assert all(pilot["status"] == "partial" for pilot in book["pilots"])


def test_does_not_count_player_core_dependency_as_part_of_player_core_2():
    [dependency] = coverage()["cross_book_dependencies"]
    assert dependency["id"] == "reactive-shield"
    assert dependency["counts_as_player_core_2_feat"] is False
    assert "Player Core, first printing" in dependency["locator"]
    assert dependency["id"] not in {
        rule["id"] for pilot in coverage()["pilots"] for rule in pilot["reviewed_rules"]
    }


@pytest.mark.parametrize("change", [
    {"license": "OGL"},
    {"source_locator": "Pathfinder Player Core, first printing, p. 140: Reactive Shield"},
    {"source_url": "https://2e.aonprd.com/Feats.aspx?ID=4772"},
])
def test_book_pilot_rejects_unreviewed_provenance(change):
    pilot = PILOTS[0]
    feature = replace(pilot.features[0], source=replace(pilot.features[0].source, **change))
    with pytest.raises(ValueError, match="not an exact Player Core 2"):
        replace(pilot, features=(feature, *pilot.features[1:]))


def test_book_pilot_requires_the_reviewed_rule_version():
    pilot = PILOTS[0]
    feature = replace(pilot.features[0], source=replace(pilot.features[0].source, version="other"))
    with pytest.raises(ValueError, match="reviewed rule versions"):
        replace(pilot, features=(feature, *pilot.features[1:]))


def test_published_report_command_matches_catalog():
    repo = Path(__file__).resolve().parents[3]
    raw = subprocess.check_output(
        [sys.executable, "-m", "ttrpg_engine.rulesets.catalog.player_core_2"],
        cwd=repo, text=True,
    )
    assert json.loads(raw) == json.loads(json.dumps(coverage()))
    for pilot in coverage()["pilots"]:
        for path in pilot["test_paths"]:
            assert (repo / path).is_file()
