"""Fixed, synthetic PF2e rehearsal backed by the authoritative engine."""

from __future__ import annotations

import hmac
from dataclasses import replace
from typing import Any, cast

from ttrpg_engine.combat.actions import (
    Battlefield, DamageComponent, Defense, Fighter, Weapon, prepare_economy,
)
from ttrpg_engine.combat.actions.service import strike
from ttrpg_engine.combat.encounter import Operation, Participant, start_encounter
from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService
from ttrpg_engine.commands.clock import CLOCK_ADVANCE, CLOCK_RULES_VERSION, advance_clock
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.integrations.mcp import McpError
from ttrpg_engine.integrations.mcp.protocol import INVALID_PARAMS, ProtocolError
from ttrpg_engine.maps import Cell, GridMap
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository, Transaction
from ttrpg_engine.time import replay_clock

CAMPAIGN = "synthetic-hosted-rehearsal"
SCOUT = "rehearsal-scout"
TARGET = "rehearsal-training-target"
PLAYER = "rehearsal-player"
GM = "rehearsal-operator"
ENCOUNTER = "rehearsal-encounter"
TRACKS = "rehearsal-tracks"
_STEPS = ("explore", "start", "strike", "recover")
_OPERATOR_STEPS = frozenset({"start", "recover"})
_GRANT = ActionSlot(
    CAMPAIGN, SCOUT, PLAYER, TRACKS, "rehearsal-explore", "rehearsal-explore",
    0, Visibility.PUBLIC, dc=15, modifier=5, action_budget=1,
)
_BATTLEFIELD = Battlefield(
    GridMap(8, 5, {}, {SCOUT: Cell(1, 0), TARGET: Cell(2, 0)}),
    {
        SCOUT: Fighter(30, Defense(14), speed=20, weapons={
            "sword": Weapon(8, (DamageComponent("slashing", "1d8"),)),
        }),
        TARGET: Fighter(30, Defense(13), speed=20),
    },
)


def _command(step: str, action: str, revision: int, *, actor: str = GM,
             target: str | None = None, visibility: Visibility = Visibility.SECRET,
             rules: str = PF2E_REMASTER_RULES_VERSION, campaign: str = CAMPAIGN, **parameters: Any) -> Command:
    return Command.from_mapping({
        "schema_version": 1, "campaign_id": campaign, "actor_id": actor, "target_id": target,
        "request_id": f"rehearsal-{step}", "intent_id": f"rehearsal-{step}",
        "action_id": f"rehearsal-{step}", "expected_revision": revision, "action": str(action),
        "visibility": visibility.value, "rules_version": rules, "parameters": parameters,
    })


class StagingRehearsal:
    """Expose one bounded play sequence; all mechanical inputs are server-owned."""

    campaign = CAMPAIGN
    title = "PF2e Gameplay Rehearsal"
    steps: tuple[str, ...] = _STEPS
    operator_steps = _OPERATOR_STEPS
    state_tool = "get_rehearsal_state"
    advance_tool = "advance_rehearsal"
    check_steps = {"explore": "check", "strike": "attack"}

    def __init__(self, repository: SQLiteRepository | PostgresRepository, public_id_key: bytes) -> None:
        # Both repositories support the same transaction methods used by the handlers.
        self._repository = cast(SQLiteRepository, repository)
        self._checks = CommandService(self._repository)
        self._public_id_key = public_id_key

    def tools(self, operator: bool) -> list[dict[str, Any]]:
        steps = [step for step in self.steps if (step in self.operator_steps) == operator]
        return [
            {
                "name": self.state_tool,
                "description": f"Read {self.title} progress and player-visible outcomes.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": self.advance_tool,
                "description": f"Commit one authorized step in the fixed {self.title}.",
                "inputSchema": {
                    "type": "object", "properties": {
                        "step": {"type": "string", "enum": steps},
                        "expected_revision": {"type": "integer", "minimum": 0},
                    }, "required": ["step", "expected_revision"], "additionalProperties": False,
                },
                "annotations": {"idempotentHint": True},
            },
        ]

    def call(self, name: str, arguments: dict[str, Any], operator: bool) -> dict[str, Any]:
        if name == self.state_tool and not arguments:
            return self.state()
        if name != self.advance_tool or arguments.keys() != {"step", "expected_revision"}:
            raise ProtocolError(INVALID_PARAMS, "Invalid rehearsal tool arguments")
        step, revision = arguments["step"], arguments["expected_revision"]
        if not isinstance(step, str) or step not in self.steps or type(revision) is not int or revision < 0:
            raise ProtocolError(INVALID_PARAMS, "Invalid rehearsal step or revision")
        if (step in self.operator_steps) != operator:
            raise McpError("access_denied", "Rehearsal step unavailable for this role")
        index = self.steps.index(step)
        if revision != index:
            raise McpError("stale_revision", "Use the revision for the requested rehearsal step")
        try:
            self._execute(step, revision)
        except ContractError as error:
            raise McpError(str(error.code), "The rehearsal step could not commit") from error
        return self.state()

    def state(self) -> dict[str, Any]:
        with self._repository.transaction() as tx:
            events = tx.events(self.campaign)
            receipts = []
            for step, event in zip(self.steps, events):
                # Keep the existing progress list and historical public IDs. New
                # deterministic steps use a separate, event-based HMAC namespace.
                public: dict[str, Any] = {"step": step, "revision": event.sequence}
                if event.receipt_id is None:
                    expected = {"recover": {"clock.advanced", "clock.occurrence_due"},
                                "next_turn": {"combat.turn_sequence"}}
                    if event.event_type not in expected.get(step, set()):
                        raise RuntimeError("Rehearsal receipt missing")
                    identity = f"staging-rehearsal-event:{event.event_id}"
                    public["kind"] = "event"
                else:
                    receipt = tx.receipt(self.campaign, event.receipt_id)
                    if receipt is None:
                        raise RuntimeError("Rehearsal receipt missing")
                    identity = f"staging-rehearsal:{event.receipt_id}"
                    if step in self.check_steps:
                        public["degree"] = receipt[self.check_steps[step]]["final_degree"]
                public["id"] = hmac.digest(self._public_id_key, identity.encode(), "sha256").hex()
                receipts.append(public)
            extra = self._extra_state(tx, events)
        revision = len(events)
        return {
            "campaign": self.title, "revision": revision,
            "completed": list(self.steps[:revision]),
            "next_step": self.steps[revision] if revision < len(self.steps) else None,
            "clock_tick": replay_clock(self.campaign, events).tick,
            "receipts": receipts,
        } | extra

    def _extra_state(self, tx: Transaction, events: tuple[EventEnvelope, ...]) -> dict[str, Any]:
        return {}

    def _execute(self, step: str, revision: int) -> None:
        access = ActorAccess(CAMPAIGN, GM, Role.TRUSTED_GM)
        if step == "explore":
            player = ActorAccess(CAMPAIGN, PLAYER, Role.PLAYER)
            request = _command(step, "pf2e.check", revision, actor=SCOUT,
                               target=TRACKS, visibility=Visibility.PUBLIC)
            self._checks.resolve(self._checks.declare(request, _GRANT, player), player)
        elif step == "start":
            request = _command(step, Operation.START, revision, encounter_id=ENCOUNTER)
            start_encounter(self._repository, request, access, (
                Participant(SCOUT, 30), Participant(TARGET, 0, enemy=True),
            ))
        elif step == "strike":
            request = _command(step, "combat.strike", revision, actor=SCOUT, target=TARGET,
                               encounter_id=ENCOUNTER, weapon_id="sword", ready_trigger_id=None)
            strike(self._repository, request, access, _BATTLEFIELD,
                   pending=self._strike_turn(revision, access))
        else:
            request = _command(step, CLOCK_ADVANCE, revision, rules=CLOCK_RULES_VERSION, target_tick=10)
            advance_clock(self._repository, request, access)

    def _strike_turn(self, revision: int, access: ActorAccess) -> tuple[EventEnvelope, ...]:
        begin = _command("begin", Operation.BEGIN_TURN, revision, actor=SCOUT, encounter_id=ENCOUNTER)
        try:
            event = prepare_economy(self._repository, begin, access, _BATTLEFIELD)
        except ContractError as error:
            if error.code not in {ErrorCode.STALE_REVISION, ErrorCode.ACTION_CONFLICT}:
                raise
            with self._repository.transaction() as tx:
                events = tx.events(CAMPAIGN)
            if len(events) <= revision or events[revision].event_type != "combat.strike":
                raise
            return tuple(EventEnvelope(**entry) for entry in events[revision].payload["pending"])
        # Stable event identity makes concurrently prepared requests identical.
        return (replace(event, event_id="rehearsal-begin-turn"),)
