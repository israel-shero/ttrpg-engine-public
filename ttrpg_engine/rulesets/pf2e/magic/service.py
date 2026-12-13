"""Trusted SQLite entry point for committing a cast and its consequences."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any
from uuid import uuid4

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import MAX_INTEGER, Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository

from .casting import CAST_ACTION, RULES_SOURCE, CastContext, CastIntent, ResourceUse, resolve_cast
from .model import CastingState, MagicError, Spell, require_id, require_int

@dataclass(frozen=True, slots=True)
class CastingCheckpoint:
    """Backend-owned snapshot and replay cursors for resources and actions."""

    context: CastContext
    resource_revision: int = 0
    action_revision: int = 0


# The backend derives encounter permissions, target eligibility, and disruptions
# against the reserved history. Cursors identify what its snapshot already includes.
LoadContext = Callable[[Command, str, tuple[EventEnvelope, ...]], CastingCheckpoint]


def apply_cast_expenditure(
    state: CastingState, event: EventEnvelope, *, actor_id: str, entry_id: str,
) -> CastingState:
    """Reduce a committed event in campaign order. Focus is shared by the actor."""
    if event.event_type != CAST_ACTION or event.actor_id != actor_id:
        return state
    if (event.rules_version != PF2E_REMASTER_RULES_VERSION
            or event.rules_source != RULES_SOURCE or event.visibility != Visibility.SECRET
            or event.receipt_id is None):
        raise MagicError("unsupported spell event")
    resource = ResourceUse(**event.payload["resource"])
    if not resource.focus and event.payload["entry_id"] != entry_id:
        return state
    return resource.apply(state)


def cast_spell(
    repository: SQLiteRepository,
    command: Command,
    access: ActorAccess,
    spells: Mapping[str, Spell],
    load_context: LoadContext,
) -> dict[str, Any]:
    """Reserve, resolve, and commit a spell cast under one SQLite transaction."""
    if (access.role is not Role.TRUSTED_GM or not access.principal_id
            or access.campaign_id != command.campaign_id):
        raise ContractError(ErrorCode.FORBIDDEN, "cast unavailable")
    parameters = command.parameters
    if (command.action != CAST_ACTION or command.rules_version != PF2E_REMASTER_RULES_VERSION
            or command.visibility is not Visibility.SECRET or command.target_id is None
            or command.expected_revision >= MAX_INTEGER
            or parameters.keys() != {"entry_id", "spell_id", "slot_id"}):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid cast declaration")
    entry_id = parameters["entry_id"]
    try:
        require_id(entry_id, "casting entry ID")
        intent = CastIntent(parameters["spell_id"], command.target_id, parameters["slot_id"])
    except MagicError as error:
        raise ContractError(ErrorCode.INVALID_COMMAND, str(error)) from error

    with repository.transaction() as transaction:
        previous = transaction.reserve(command)
        if previous is not None:
            return previous
        history = transaction.events(command.campaign_id)
        try:
            checkpoint = load_context(command, entry_id, history)
            context = checkpoint.context
            require_int(checkpoint.resource_revision, 0, command.expected_revision,
                        "resource revision")
            require_int(checkpoint.action_revision, 0, command.expected_revision,
                        "action revision")
            state = context.state
            actions_remaining = context.actions_remaining
            for old in history[min(checkpoint.resource_revision, checkpoint.action_revision):]:
                if old.event_type != CAST_ACTION or old.actor_id != command.actor_id:
                    continue
                if old.sequence > checkpoint.resource_revision:
                    state = apply_cast_expenditure(state, old, actor_id=command.actor_id,
                                                   entry_id=entry_id)
                if old.sequence > checkpoint.action_revision:
                    actions_remaining -= old.payload["actions_spent"]
            cast = resolve_cast(intent, replace(context, state=state,
                                                actions_remaining=actions_remaining), spells)
        except MagicError as error:
            raise ContractError(ErrorCode.ACTION_CONFLICT, str(error)) from error

        event = EventEnvelope(
            schema_version=1,
            event_id=uuid4().hex,
            campaign_id=command.campaign_id,
            sequence=command.expected_revision + 1,
            causation_id=None,
            actor_id=command.actor_id,
            rules_version=command.rules_version,
            in_world_time=history[-1].in_world_time if history else 0,
            visibility=command.visibility,
            receipt_id=uuid4().hex,
            event_type=CAST_ACTION,
            rules_source=RULES_SOURCE,
            payload={
                "entry_id": entry_id,
                "spell_id": intent.spell_id,
                "target_id": intent.target_id,
                "rank": cast.rank,
                "actions_spent": cast.action.cost,
                "attack": cast.attack,
                "resource": asdict(cast.resource),
                "disrupted": cast.disrupted,
                "damage_type": cast.damage_type,
                "damage": cast.damage,
            },
        )
        # Empty roll fields record an interruption without inventing a die result.
        receipt = {
            "check": asdict(cast.check) if cast.check is not None else None,
            "damage_roll": asdict(cast.damage_roll) if cast.damage_roll is not None else None,
        }
        result = {
            "status": "committed",
            "event_id": event.event_id,
            "receipt_id": event.receipt_id,
            "disrupted": cast.disrupted,
        }
        transaction.commit_outcome(command, event, receipt, result)
    return result
