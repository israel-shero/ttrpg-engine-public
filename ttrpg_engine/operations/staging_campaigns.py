"""In-code campaign projection fixtures for synthetic staging only."""

from __future__ import annotations

from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.integrations.mcp.__main__ import ACTOR_ID, CAMPAIGN_ID, PRINCIPAL_ID, _LocalDirectory
from ttrpg_engine.migration.player_checkpoint import ReviewedPlayerCheckpoint
from ttrpg_engine.projections.campaigns import CampaignLabel, PartyMember
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.security import Membership

_VOYAGE = "synthetic-discovery-voyage"
_PRIVATE = "synthetic-discovery-private"
_EXPEDITION_OPENING = ReviewedPlayerCheckpoint(
    source_label="Synthetic expedition briefing",
    source_checkpoint="trailhead-opening",
    location="Expedition Trailhead",
    phase="approach",
    description="The party has reached the trailhead and can look for tracks.",
    pending_decisions=("Whether to inspect the trail.",),
)
_LABELS = {
    CAMPAIGN_ID: CampaignLabel("Practice Expedition", "pf2e", PF2E_REMASTER_RULES_VERSION),
    _VOYAGE: CampaignLabel("Practice Voyage", "synthetic-other", "fixture-1"),
    _PRIVATE: CampaignLabel("Private Fixture Sentinel", "pf2e", PF2E_REMASTER_RULES_VERSION),
}
_PARTIES = {
    CAMPAIGN_ID: (
        PartyMember(ACTOR_ID, "Practice Scout", Visibility.PUBLIC, (8, 12), Visibility.PUBLIC),
        PartyMember("synthetic-guide", "Practice Guide", Visibility.PUBLIC, (17, 18), Visibility.SECRET),
        PartyMember("synthetic-hidden", "Hidden Actor Sentinel", Visibility.SECRET, (90, 92), Visibility.SECRET),
    ),
}


class StagingCampaignDirectory(_LocalDirectory):
    """Bind the gateway principal to the write fixture and a read-only second fixture."""

    def membership(self, campaign_id: str, principal_id: str) -> Membership | None:
        if (campaign_id, principal_id) == (_VOYAGE, PRINCIPAL_ID):
            return Membership(campaign_id, principal_id, Role.PLAYER)
        return super().membership(campaign_id, principal_id)

    def campaign_ids(self, principal_id: str) -> tuple[str, ...]:
        # Include a known denied candidate to exercise the service membership boundary.
        return tuple(_LABELS) if principal_id == PRINCIPAL_ID else ()

    def label(self, campaign_id: str) -> CampaignLabel | None:
        return _LABELS.get(campaign_id)

    def party(self, campaign_id: str) -> tuple[PartyMember, ...]:
        return _PARTIES.get(campaign_id, ())

    def player_checkpoint(self, campaign_id: str) -> ReviewedPlayerCheckpoint | None:
        return _EXPEDITION_OPENING if campaign_id == CAMPAIGN_ID else None
