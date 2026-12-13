"""Trusted declaration and receipt-bound command execution."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from uuid import uuid4

from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.randomness import roll_dice
from ttrpg_engine.rulesets.pf2e.checks import (
    PF2E_REMASTER_RULES_SOURCE,
    PF2E_REMASTER_RULES_VERSION,
    resolve_pf2e_check,
)
from ttrpg_engine.storage.sqlite import SQLiteRepository

CHECK_ACTION = "pf2e.check"


class Followup(StrEnum):
    DAMAGE = "damage"
    HEALING = "healing"


@dataclass(frozen=True, slots=True)
class ActorAccess:
    """Identity and campaign membership established by the caller's auth layer."""

    campaign_id: str
    principal_id: str
    role: Role


@dataclass(frozen=True, slots=True)
class ActionSlot:
    """Server-issued action grant. Never decode grants from player input."""

    campaign_id: str
    actor_id: str
    owner_id: str
    target_id: str | None
    action_id: str
    intent_id: str
    expected_revision: int
    visibility: Visibility
    dc: int
    modifier: int
    action_budget: int
    cost: int = 1
    followup: Followup | None = None


@dataclass(frozen=True, slots=True)
class Declaration:
    command: Command
    slot: ActionSlot


def _authorize(command: Command, slot: ActionSlot, access: ActorAccess) -> None:
    if (
        not access.principal_id or access.campaign_id != slot.campaign_id
        or (access.role is not Role.TRUSTED_GM and not (
            access.role is Role.PLAYER and slot.owner_id == access.principal_id
            and slot.visibility is Visibility.PUBLIC
        ))
    ):
        raise ContractError(ErrorCode.FORBIDDEN, "action unavailable")
    if (
        command.campaign_id != slot.campaign_id or command.actor_id != slot.actor_id
        or command.target_id != slot.target_id or command.action_id != slot.action_id
        or command.intent_id != slot.intent_id or command.expected_revision != slot.expected_revision
        or command.visibility is not slot.visibility
    ):
        raise ContractError(ErrorCode.ACTION_CONFLICT, "action does not match its declaration")
    if (
        command.action != CHECK_ACTION or command.rules_version != PF2E_REMASTER_RULES_VERSION
        or command.parameters
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "unsupported check declaration")
    if (
        type(slot.dc) is not int or not 0 <= slot.dc <= 200 or type(slot.modifier) is not int
        or type(slot.action_budget) is not int or type(slot.cost) is not int
        or not 1 <= slot.cost <= slot.action_budget
        or (slot.followup is not None and (
            not isinstance(slot.followup, Followup) or slot.target_id is None
        ))
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid action grant")


def _visible_result(result: dict[str, Any], access: ActorAccess) -> dict[str, Any]:
    return result if access.role is Role.TRUSTED_GM else {"status": result["status"]}


class CommandService:
    def __init__(self, repository: SQLiteRepository):
        self._repository = repository

    def declare(self, command: Command, slot: ActionSlot, access: ActorAccess) -> Declaration:
        """Validate a wire command against a trusted grant without drawing."""
        _authorize(command, slot, access)
        return Declaration(command, slot)

    def resolve(self, declaration: Declaration, access: ActorAccess) -> dict[str, Any]:
        """Reserve, resolve and commit once before returning a caller-safe result."""
        command, slot = declaration.command, declaration.slot
        _authorize(command, slot, access)
        stored_command = Command.from_mapping(command.to_mapping() | {
            "parameters": {"grant": {
                "owner_id": slot.owner_id, "dc": slot.dc, "modifier": slot.modifier,
                "action_budget": slot.action_budget, "cost": slot.cost,
                "followup": slot.followup.value if slot.followup else None,
            }},
        })
        with self._repository.transaction() as tx:
            previous = tx.reserve(stored_command)
            if previous is not None:
                return _visible_result(previous, access)

            history = tx.events(command.campaign_id)
            spent = sum(
                entry.payload["action_cost"] for entry in history
                if entry.actor_id == command.actor_id and entry.event_type == "check.resolved"
            )
            if spent + slot.cost > slot.action_budget:
                raise ContractError(ErrorCode.ACTION_CONFLICT, "action budget exhausted")

            check = resolve_pf2e_check(dc=slot.dc, base_modifier=slot.modifier)
            receipt_id = uuid4().hex
            event_id = uuid4().hex
            receipt: dict[str, Any] = {"check": asdict(check)}
            effect = None
            if slot.followup is not None and check.final_degree in ("success", "critical_success"):
                roll = roll_dice("1d6")
                effect = {"kind": slot.followup.value, "target_id": slot.target_id,
                          "amount": roll.total}
                receipt["followup"] = {
                    "parent_receipt_id": receipt_id, "action_id": command.action_id,
                    "trigger": check.final_degree, "effect": effect, "roll": asdict(roll),
                }
            event = EventEnvelope(
                schema_version=1, event_id=event_id, campaign_id=command.campaign_id,
                sequence=command.expected_revision + 1, causation_id=None,
                actor_id=command.actor_id, rules_version=command.rules_version,
                in_world_time=history[-1].in_world_time if history else 0,
                visibility=command.visibility, receipt_id=receipt_id,
                event_type="check.resolved", rules_source=PF2E_REMASTER_RULES_SOURCE,
                payload={"action_id": command.action_id, "action_cost": slot.cost, "effect": effect},
            )
            result = {"status": "committed", "event_id": event_id, "receipt_id": receipt_id,
                      "degree": check.final_degree}
            tx.commit_outcome(stored_command, event, receipt, result)
            return _visible_result(result, access)


from .service import (  # noqa: E402
    PersistentCommandService,
    cast_handler,
    check_handler,
    clock_handler,
    encounter_start_handler,
    inventory_handler,
    strike_handler,
)

__all__ = [
    "ActionSlot",
    "ActorAccess",
    "CHECK_ACTION",
    "CommandService",
    "Followup",
    "PersistentCommandService",
    "cast_handler",
    "check_handler",
    "clock_handler",
    "encounter_start_handler",
    "inventory_handler",
    "strike_handler",
]
