"""Trusted application entry points for the encounter reducer."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import uuid4

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import (
    IDENTIFIER,
    MAX_INTEGER,
    Command,
    ContractError,
    ErrorCode,
    Role,
    Visibility,
)
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.randomness import roll_dice
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository

from .model import (
    EVENT_PREFIX,
    RULES_SOURCE,
    ActionRule,
    EncounterState,
    Operation,
    Participant,
    apply_event,
    replay_encounter,
    validate_participants,
)

_ACTION_OPERATIONS = frozenset({Operation.ACT, Operation.READY, Operation.USE_READY})

# Resolve the current actor's capabilities and the particular action's requirements
# against authoritative state. Return None to deny the action.
ActionResolver = Callable[[EncounterState, str, str], ActionRule | None]


@dataclass(frozen=True, slots=True)
class Transition:
    event: EventEnvelope
    state: EncounterState


def _validate_command(command: Command, access: ActorAccess) -> Operation:
    if (
        access.role is not Role.TRUSTED_GM or not access.principal_id
        or access.campaign_id != command.campaign_id
    ):
        raise ContractError(ErrorCode.FORBIDDEN, "encounter unavailable")
    if (
        command.visibility != Visibility.SECRET or command.target_id is not None
        or command.expected_revision >= MAX_INTEGER
        or command.rules_version != PF2E_REMASTER_RULES_VERSION
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "unsupported encounter declaration")
    try:
        return Operation(command.action)
    except ValueError as error:
        raise ContractError(ErrorCode.INVALID_COMMAND, "unsupported encounter operation") from error


def _event(
    command: Command, history: tuple[EventEnvelope, ...], payload: dict[str, Any],
    receipt_id: str | None = None, causation_id: str | None = None,
) -> EventEnvelope:
    return EventEnvelope(
        schema_version=1, event_id=uuid4().hex, campaign_id=command.campaign_id,
        sequence=command.expected_revision + 1, causation_id=causation_id,
        actor_id=command.actor_id, rules_version=command.rules_version,
        in_world_time=history[-1].in_world_time if history else 0,
        visibility=command.visibility, receipt_id=receipt_id, event_type=command.action,
        rules_source=RULES_SOURCE, payload=payload,
    )


def _parameters(command: Command, extra: set[str]) -> dict[str, Any]:
    params = command.parameters
    if (params.keys() != extra | {"encounter_id"}
            or not isinstance(params["encounter_id"], str)
            or not IDENTIFIER.fullmatch(params["encounter_id"])):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid encounter parameters")
    return params


def prepare_transition(
    command: Command, access: ActorAccess, history: tuple[EventEnvelope, ...], *,
    resolve_action: ActionResolver | None = None,
) -> Transition:
    """Validate and stage a deterministic encounter event for trusted append."""
    operation = _validate_command(command, access)
    if operation is Operation.START:
        raise ContractError(ErrorCode.INVALID_COMMAND, "start requires committed initiative")
    history = tuple(event for event in history if event.campaign_id == command.campaign_id)
    if (history[-1].sequence if history else 0) != command.expected_revision:
        raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
    extra = {
        Operation.READY: {"action", "trigger"},
        Operation.TRIGGER: {"trigger", "source_event_id"},
        Operation.ACT: {"action", "trigger_event_id"},
        Operation.USE_READY: {"action", "trigger_event_id"},
    }.get(operation, set())
    payload = _parameters(command, extra)
    state = replay_encounter(history, command.campaign_id, payload["encounter_id"])
    if state is None or state.ended:
        raise ContractError(ErrorCode.ACTION_CONFLICT, "encounter unavailable")

    if operation in _ACTION_OPERATIONS:
        action = payload["action"]
        state.combatant(command.actor_id)
        rule = (
            resolve_action(state, command.actor_id, action)
            if resolve_action is not None and isinstance(action, str) else None
        )
        if rule is None or action != rule.action:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "actor cannot use the action")
        if payload.get("trigger_event_id") is not None and rule.trigger is None and operation is Operation.ACT:
            raise ContractError(ErrorCode.INVALID_COMMAND, "action has no trigger")
        payload.update(kind=rule.kind.value, cost=rule.cost, rule_trigger=rule.trigger)
    causation_id = payload.pop("source_event_id", payload.get("trigger_event_id"))
    if causation_id is not None and (
        not isinstance(causation_id, str) or not IDENTIFIER.fullmatch(causation_id)
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid trigger reference")
    event = _event(command, history, payload, causation_id=causation_id)
    return Transition(event, apply_event(state, event))


def start_encounter(
    repository: SQLiteRepository, command: Command, access: ActorAccess,
    participants: tuple[Participant, ...],
) -> dict[str, Any]:
    """Draw initiative once for each predeclared participant in one transaction."""
    if _validate_command(command, access) is not Operation.START:
        raise ContractError(ErrorCode.INVALID_COMMAND, "start declaration required")
    payload = _parameters(command, set())
    encounter_id = payload["encounter_id"]
    if not command.actor_id == access.principal_id:
        raise ContractError(ErrorCode.FORBIDDEN, "encounter start requires its GM actor")
    validate_participants(participants)
    payload["participants"] = [asdict(participant) for participant in participants]
    reservation = Command.from_mapping(command.to_mapping() | {"parameters": payload})
    with repository.transaction() as tx:
        previous = tx.reserve(reservation)
        if previous is not None:
            return previous
        history = tx.events(command.campaign_id)
        if any(
            event.event_type.startswith(EVENT_PREFIX)
            and event.payload.get("encounter_id") == encounter_id for event in history
        ):
            raise ContractError(ErrorCode.ACTION_CONFLICT, "encounter ID already used")

        receipt_id = uuid4().hex
        rolls = {p.actor_id: roll_dice(f"1d20{p.modifier:+d}") for p in participants}
        event = _event(command, history, payload | {
            "initiative": {actor_id: roll.total for actor_id, roll in rolls.items()},
        }, receipt_id)
        apply_event(None, event)
        receipt = {"initiative": {actor_id: asdict(roll) for actor_id, roll in rolls.items()}}
        result = {"status": "committed", "event_id": event.event_id, "receipt_id": receipt_id}
        tx.commit_outcome(reservation, event, receipt, result)
        return result
