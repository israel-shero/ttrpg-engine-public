"""Replayable PF2e Remaster encounter economy."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from ttrpg_engine.contracts import IDENTIFIER, ContractError, ErrorCode
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION

RULES_SOURCE = "Pathfinder Player Core, pp. 415–416, 435–437 (PF2e Remaster)"
EVENT_PREFIX = "encounter."
TURN_ACTIONS = 3


class Operation(StrEnum):
    START = "encounter.start"
    BEGIN_TURN = "encounter.begin_turn"
    END_TURN = "encounter.end_turn"
    END = "encounter.end"
    ACT = "encounter.act"
    DELAY = "encounter.delay"
    RETURN = "encounter.return"
    READY = "encounter.ready"
    TRIGGER = "encounter.trigger"
    USE_READY = "encounter.use_ready"


class ActionKind(StrEnum):
    ACTION = "action"
    FREE = "free"
    REACTION = "reaction"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(ErrorCode.ACTION_CONFLICT, message)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class Participant:
    actor_id: str
    modifier: int
    skill: str = "perception"
    enemy: bool = False
    hidden: bool = False
    reaction_before_first_turn: bool = False

    def __post_init__(self) -> None:
        _require(_identifier(self.actor_id) and _identifier(self.skill), "invalid participant")
        _require(type(self.modifier) is int and -10_000 <= self.modifier <= 10_000,
                 "invalid initiative modifier")
        _require(all(type(flag) is bool for flag in (
            self.enemy, self.hidden, self.reaction_before_first_turn,
        )), "invalid participant flags")


@dataclass(frozen=True, slots=True)
class ActionRule:
    """An already-authorized rules action and its economy requirements."""

    action: str
    kind: ActionKind
    cost: int = 0
    trigger: str | None = None

    def __post_init__(self) -> None:
        _require(_identifier(self.action) and isinstance(self.kind, ActionKind)
                 and type(self.cost) is int, "invalid action rule")
        if self.kind is ActionKind.ACTION:
            _require(1 <= self.cost <= TURN_ACTIONS and self.trigger is None,
                     "invalid action cost or trigger")
        else:
            _require(
                self.cost == 0 and (
                    _identifier(self.trigger) if self.trigger is not None
                    else self.kind is ActionKind.FREE
                ),
                "invalid free action or reaction",
            )


@dataclass(frozen=True, slots=True)
class ReadiedAction:
    rule: ActionRule
    trigger: str


@dataclass(frozen=True, slots=True)
class Combatant:
    participant: Participant
    initiative: int
    actions: int = 0
    reaction: bool = False
    delayed_round: int | None = None
    readied: ReadiedAction | None = None
    started_acting: bool = False


@dataclass(frozen=True, slots=True)
class Trigger:
    event_id: str
    kind: str
    used_by: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class EncounterState:
    campaign_id: str
    encounter_id: str
    combatants: tuple[Combatant, ...]
    round_number: int = 1
    current_actor: str | None = None
    cursor_actor: str | None = None
    completed_actor: str | None = None
    trigger: Trigger | None = None
    trigger_source: tuple[str, str] | None = None
    ended: bool = False

    def combatant(self, actor_id: str) -> Combatant:
        for combatant in self.combatants:
            if combatant.participant.actor_id == actor_id:
                return combatant
        raise ContractError(ErrorCode.ACTION_CONFLICT, "actor unavailable")

    def _with_combatant(self, combatant: Combatant, **changes: Any) -> EncounterState:
        return replace(self, combatants=tuple(
            combatant if item.participant.actor_id == combatant.participant.actor_id else item
            for item in self.combatants
        ), **changes)

    def player_roster(self) -> tuple[str, ...]:
        """Visible initiative order without positions, round, rolls, or turn metadata."""
        return tuple(item.participant.actor_id for item in self.combatants
                     if not item.participant.hidden)


def validate_participants(participants: tuple[Participant, ...]) -> None:
    _require(1 <= len(participants) <= 100, "invalid encounter roster size")
    _require(len({participant.actor_id for participant in participants}) == len(participants),
             "duplicate encounter participant")


def apply_event(state: EncounterState | None, event: EventEnvelope) -> EncounterState:
    """Apply a committed encounter event. Roll results come exclusively from history."""
    _require(event.visibility == "secret", "encounter events require trusted visibility")
    _require(event.rules_version == PF2E_REMASTER_RULES_VERSION
             and event.rules_source == RULES_SOURCE, "unsupported encounter rules")
    operation = Operation(event.event_type)
    payload = event.payload
    encounter_id = payload["encounter_id"]
    _require(_identifier(encounter_id), "invalid encounter ID")
    if operation is Operation.START:
        _require(state is None and event.receipt_id is not None, "invalid encounter start")
        participants = tuple(Participant(**entry) for entry in payload["participants"])
        validate_participants(participants)
        totals = payload["initiative"]
        _require(totals.keys() == {participant.actor_id for participant in participants},
                 "initiative roster mismatch")
        _require(all(type(totals[p.actor_id]) is int
                     and 1 <= totals[p.actor_id] - p.modifier <= 20 for p in participants),
                 "invalid initiative totals")
        ordered = sorted(participants, key=lambda p: (-totals[p.actor_id], not p.enemy))
        return EncounterState(event.campaign_id, encounter_id, tuple(
            Combatant(p, totals[p.actor_id], reaction=p.reaction_before_first_turn)
            for p in ordered
        ))

    _require(event.receipt_id is None, "deterministic encounter events have no roll receipt")
    if (state is None or state.ended or state.campaign_id != event.campaign_id
            or state.encounter_id != encounter_id):
        raise ContractError(ErrorCode.ACTION_CONFLICT, "encounter unavailable")

    actor_id = event.actor_id
    if operation is Operation.END:
        return replace(state, ended=True, current_actor=None, completed_actor=None,
                       trigger=None, trigger_source=None)
    trigger_source = (event.event_id, actor_id)
    if operation is Operation.BEGIN_TURN:
        return replace(_begin_turn(state, actor_id), trigger_source=trigger_source)
    if operation is Operation.TRIGGER:
        return _open_trigger(state, event)
    combatant = state.combatant(actor_id)
    if operation is Operation.END_TURN:
        _require(state.current_actor == actor_id, "actor does not have the current turn")
        return state._with_combatant(replace(combatant, actions=0), current_actor=None,
                                    completed_actor=actor_id, trigger=None,
                                    trigger_source=trigger_source)
    if operation is Operation.DELAY:
        _require(state.current_actor == actor_id and not combatant.started_acting
                 and combatant.delayed_round is None, "delay requires the start of the turn")
        return state._with_combatant(
            replace(combatant, delayed_round=state.round_number, started_acting=True),
            current_actor=None, completed_actor=None, trigger=None, trigger_source=None,
        )
    if operation is Operation.RETURN:
        return _return_to_order(state, combatant)
    next_state = _apply_action(state, combatant, operation, payload)
    if operation is Operation.READY or (
        operation is Operation.ACT and payload["rule_trigger"] is None
    ):
        return replace(next_state, trigger_source=trigger_source)
    return next_state


def _begin_turn(state: EncounterState, actor_id: str) -> EncounterState:
    _require(state.current_actor is None, "a turn is already in progress")
    order = [item.participant.actor_id for item in state.combatants]
    index = order.index(state.cursor_actor) + 1 if state.cursor_actor is not None else 0
    round_number = state.round_number + (index == len(order))
    expected = order[index % len(order)]
    _require(actor_id == expected, "actor is out of initiative order")
    combatant = state.combatant(expected)
    _require(combatant.delayed_round is None or combatant.delayed_round < round_number,
             "delayed turn encountered before its next initiative slot")
    return state._with_combatant(
        replace(combatant, actions=TURN_ACTIONS, reaction=True,
                delayed_round=None, readied=None, started_acting=False),
        round_number=round_number, current_actor=actor_id, cursor_actor=actor_id,
        completed_actor=None, trigger=None,
    )


def _return_to_order(state: EncounterState, combatant: Combatant) -> EncounterState:
    anchor = state.completed_actor
    if combatant.delayed_round is None or anchor is None or state.current_actor is not None:
        raise ContractError(ErrorCode.ACTION_CONFLICT, "return requires a completed turn")
    actor_id = combatant.participant.actor_id
    order = [item for item in state.combatants if item.participant.actor_id != actor_id]
    index = next(i for i, item in enumerate(order) if item.participant.actor_id == anchor)
    order.insert(index + 1, replace(combatant, delayed_round=None))
    return replace(state, combatants=tuple(order), current_actor=actor_id,
                   cursor_actor=actor_id, completed_actor=None, trigger=None, trigger_source=None)


def _open_trigger(state: EncounterState, event: EventEnvelope) -> EncounterState:
    kind = event.payload["trigger"]
    _require(event.causation_id is not None and state.trigger_source == (
        event.causation_id, event.actor_id,
    ) and _identifier(kind), "trigger requires an unused current occurrence")
    return replace(state, trigger=Trigger(event.event_id, kind), trigger_source=None)


def _apply_action(
    state: EncounterState, combatant: Combatant, operation: Operation, payload: Mapping[str, Any],
) -> EncounterState:
    actor_id = combatant.participant.actor_id
    _require(combatant.delayed_round is None, "delaying actor cannot act")
    rule = ActionRule(
        payload["action"], ActionKind(payload["kind"]), payload["cost"], payload["rule_trigger"],
    )
    if operation is Operation.READY:
        _require(
            state.current_actor == actor_id and combatant.actions >= 2
            and (rule.kind is ActionKind.FREE or rule.kind is ActionKind.ACTION and rule.cost == 1)
            and rule.trigger is None and _identifier(payload["trigger"]),
            "ready requires two actions and an eligible single or free action",
        )
        return state._with_combatant(
            replace(combatant, actions=0, readied=ReadiedAction(rule, payload["trigger"])),
            current_actor=None, completed_actor=actor_id, trigger=None,
        )

    trigger_kind = rule.trigger
    consumes_reaction = rule.kind is ActionKind.REACTION
    if operation is Operation.USE_READY:
        ready = combatant.readied
        if ready is None or ready.rule != rule:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "readied action unavailable")
        trigger_kind = ready.trigger
        consumes_reaction = True

    if trigger_kind is None:
        _require(state.current_actor == actor_id and combatant.actions >= rule.cost,
                 "insufficient actions or actor is out of turn")
        return state._with_combatant(
            replace(combatant, actions=combatant.actions - rule.cost, started_acting=True),
            trigger=None,
        )

    trigger = state.trigger
    if (trigger is None or trigger.event_id != payload["trigger_event_id"]
            or trigger.kind != trigger_kind or actor_id in trigger.used_by):
        raise ContractError(ErrorCode.ACTION_CONFLICT, "trigger unavailable")
    _require(not consumes_reaction or combatant.reaction, "reaction unavailable")
    return state._with_combatant(
        replace(combatant, reaction=combatant.reaction and not consumes_reaction,
                readied=None if operation is Operation.USE_READY else combatant.readied,
                started_acting=combatant.started_acting or state.current_actor == actor_id),
        trigger=replace(trigger, used_by=trigger.used_by | {actor_id}),
    )


def replay_encounter(
    events: Iterable[EventEnvelope], campaign_id: str, encounter_id: str,
) -> EncounterState | None:
    """Resume an encounter from committed events in increasing campaign sequence."""
    state = None
    revision = 0
    for event in events:
        if (event.campaign_id != campaign_id or not event.event_type.startswith(EVENT_PREFIX)
                or event.payload.get("encounter_id") != encounter_id):
            continue
        _require(event.sequence > revision, "encounter history is out of order")
        state = apply_event(state, event)
        revision = event.sequence
    return state
