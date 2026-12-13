"""Deterministic campaign clock advancement for the persistent command service.

The clock reducer in :mod:`ttrpg_engine.time` plans one authorized step at a
time. This module binds that planner to the durable command path so time only
moves through a reserved, atomic, replayable command with a stored result.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import MAX_INTEGER, Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.storage.sqlite import SQLiteRepository
from ttrpg_engine.time import ClockError, apply_clock_event, next_advance, replay_clock

CLOCK_ADVANCE = "clock.advance"
CLOCK_RULES_VERSION = "calendar-v1"
CLOCK_RULES_SOURCE = "synthetic campaign clock"


def _authorize(command: Command, access: ActorAccess) -> None:
    if (
        access.role is not Role.TRUSTED_GM or not access.principal_id
        or access.campaign_id != command.campaign_id
    ):
        raise ContractError(ErrorCode.FORBIDDEN, "clock unavailable")
    if (
        command.action != CLOCK_ADVANCE or command.visibility is not Visibility.SECRET
        or command.target_id is not None or command.expected_revision >= MAX_INTEGER
        or command.rules_version != CLOCK_RULES_VERSION
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid clock declaration")


def _parameters(command: Command) -> int:
    params = command.parameters
    target = params.get("target_tick")
    if params.keys() != {"target_tick"} or type(target) is not int or target < 0:
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid clock parameters")
    return target


def advance_clock(
    repository: SQLiteRepository, command: Command, access: ActorAccess,
) -> dict[str, Any]:
    """Commit exactly one authorized clock step toward the requested target tick.

    Validation and the reducer run before any state is written. A retry with the
    same request identity returns the original result; a different payload for
    the same request conflicts. No wall-clock time is read.
    """
    _authorize(command, access)
    target = _parameters(command)
    with repository.transaction() as tx:
        previous = tx.reserve(command)
        if previous is not None:
            return previous
        history = tx.events(command.campaign_id)
        state = replay_clock(command.campaign_id, history)
        try:
            step = next_advance(state, target)
        except ClockError as error:
            raise ContractError(ErrorCode.ACTION_CONFLICT, str(error)) from error
        if step is None:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "clock already at target")
        event = EventEnvelope(
            schema_version=1, event_id=uuid4().hex, campaign_id=command.campaign_id,
            sequence=command.expected_revision + 1, causation_id=None,
            actor_id=command.actor_id, rules_version=command.rules_version,
            in_world_time=step.in_world_time, visibility=command.visibility,
            receipt_id=None, event_type=step.event_type,
            rules_source=CLOCK_RULES_SOURCE, payload=dict(step.payload),
        )
        apply_clock_event(state, event)
        result = {
            "status": "committed", "event_id": event.event_id,
            "revision": event.sequence, "in_world_time": step.in_world_time,
            "event_type": step.event_type,
        }
        tx.commit_event_result(command, event, result)
        return result
