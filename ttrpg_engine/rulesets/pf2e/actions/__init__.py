"""The first local PF2e exploration action, using a synthetic trail scenario."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService
from ttrpg_engine.contracts import Command, Role, Visibility
from ttrpg_engine.events import EventEnvelope, EventLog, Snapshot
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.rulesets.pf2e.checks import (
    PF2E_REMASTER_RULES_VERSION,
    Modifier,
    resolve_typed_modifiers,
)
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError

CAMPAIGN = "synthetic-trail"
TARGET = "trail-fork"


@dataclass(frozen=True, slots=True)
class ActorSheet:
    actor_id: str
    owner_id: str
    survival: int
    exploration_budget: int


SCOUT = ActorSheet("scout", "scout-player", 6, 1)


@dataclass(frozen=True, slots=True)
class SurveyRuling:
    """A trusted local GM declaration for a single Survival check."""

    dc: int
    visibility: Visibility
    circumstance: Modifier | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.visibility, Visibility):
            raise ValueError("visibility must be public or secret")
        if self.circumstance is not None and self.circumstance.modifier_type != "circumstance":
            raise ValueError("survey adjustments must be circumstance modifiers")


class _SurveyReducer:
    def initial_state(self, campaign_id: str) -> dict[str, Any]:
        return {"surveys_remaining": SCOUT.exploration_budget}

    def apply(self, state: dict[str, Any], event: EventEnvelope) -> dict[str, Any]:
        if (event.actor_id == SCOUT.actor_id and event.event_type == "check.resolved"
                and event.payload.get("action_id") == "survey-trail-fork"):
            return {"surveys_remaining": state["surveys_remaining"] - event.payload["action_cost"]}
        return state


class TrailSurvey:
    def __init__(self, repository: SQLiteRepository) -> None:
        self._repository = repository
        self._commands = CommandService(repository)

    def initialize(self) -> None:
        """Create the synthetic campaign once without overwriting its history."""
        with self._repository.transaction() as tx:
            try:
                tx.campaign_revision(CAMPAIGN)
            except StorageError:
                tx.create_campaign(CAMPAIGN)

    def survey(self, request_id: str, revision: int, ruling: SurveyRuling) -> dict[str, Any]:
        """Resolve the GM-declared survey and persist its exploration cost."""
        adjustments = (ruling.circumstance,) if ruling.circumstance else ()
        modifier = resolve_typed_modifiers(SCOUT.survival, adjustments).total_modifier
        slot = ActionSlot(
            campaign_id=CAMPAIGN, actor_id=SCOUT.actor_id, owner_id=SCOUT.owner_id,
            target_id=TARGET, action_id="survey-trail-fork", intent_id="survey-trail-fork",
            expected_revision=revision, visibility=ruling.visibility, dc=ruling.dc,
            modifier=modifier, action_budget=SCOUT.exploration_budget,
        )
        command = Command.from_mapping({
            "schema_version": 1, "campaign_id": CAMPAIGN, "request_id": request_id,
            "intent_id": slot.intent_id, "action_id": slot.action_id,
            "expected_revision": revision, "action": "pf2e.check", "actor_id": SCOUT.actor_id,
            "target_id": TARGET, "rules_version": PF2E_REMASTER_RULES_VERSION,
            "visibility": ruling.visibility.value, "parameters": {},
        })
        gm = ActorAccess(CAMPAIGN, "local-gm", Role.TRUSTED_GM)
        return self._commands.resolve(self._commands.declare(command, slot, gm), gm)

    def replay(self) -> Snapshot:
        log = EventLog()
        with self._repository.transaction() as tx:
            for event in tx.events(CAMPAIGN):
                log.append(event)
        return log.snapshot(CAMPAIGN, _SurveyReducer())

    def player_view(self, public_id_key: bytes) -> dict[str, Any]:
        with self._repository.transaction() as tx:
            events = tx.events(CAMPAIGN)
        views = CampaignViews(ViewAccess(CAMPAIGN, Role.PLAYER), events,
                              public_id_key=public_id_key)
        return views.public_events()
