import json

from ttrpg_engine.migration.importer import LegacyCampaign, LegacyImport
from ttrpg_engine.migration.player_checkpoint import ReviewedPlayerCheckpoint
from ttrpg_engine.migration.reconcile import reconcile_campaign


def test_player_checkpoint_uses_reviewed_source_instead_of_restricted_reconciliation():
    restricted = LegacyImport(LegacyCampaign(
        campaign_id="synthetic", name="Waystation", gm_name="Operator",
        characters=(), events=(), current_scene="private-scene-marker",
        pending_decisions=("private-decision-marker",),
        hidden_clocks={"private-ledger-marker": 1}, source_gaps=("private-source-marker",),
    ))
    internal = reconcile_campaign(restricted).proposed_checkpoint
    assert internal["scene"] == "private-scene-marker"
    assert internal["hidden_clock_count"] == "1"

    reviewed = ReviewedPlayerCheckpoint(
        source_label="Player briefing", source_checkpoint="waystation-v1",
        location="Waystation", phase="approach", description="The gate is closed.",
    )
    public = reviewed.project(revision=0, encounter_active=False)
    payload = json.dumps(public)
    assert public["description"] == "The gate is closed."
    assert public["pending_decisions"] == []
    assert "private-" not in payload
    assert not public.keys() & {"hidden_clock_count", "source_gaps", "character_count", "event_count"}
