"""Deterministic inventory transitions for the persistent command service.

Inventory changes are pure, caller-validated state transitions in
:mod:`ttrpg_engine.inventory`. This module binds a bounded set of those
transitions to the durable command path: each command reserves a slot, replays
the authoritative snapshot from committed history, applies exactly one
operation, and commits the new snapshot and result atomically. No randomness is
involved, so an illegal command consumes nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import MAX_INTEGER, Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.inventory import Inventory, Placement
from ttrpg_engine.storage.sqlite import SQLiteRepository

INVENTORY_APPLY = "inventory.apply"
INVENTORY_RULES_VERSION = "pf2e-remaster-inventory-v1"
INVENTORY_RULES_SOURCE = (
    "Pathfinder Player Core (Remaster), pp. 269-273 (first printing, Fall 2024 errata)"
)
EVENT_TYPE = "inventory.updated"

# A loader returns the authoritative pre-command snapshot. It may replay the
# committed "inventory.updated" history and/or consult trusted server state.
InventoryLoader = Callable[[Command, tuple[EventEnvelope, ...]], Inventory]


def _authorize(command: Command, access: ActorAccess) -> None:
    if (
        access.role is not Role.TRUSTED_GM or not access.principal_id
        or access.campaign_id != command.campaign_id
    ):
        raise ContractError(ErrorCode.FORBIDDEN, "inventory unavailable")
    if (
        command.action != INVENTORY_APPLY or command.visibility is not Visibility.SECRET
        or command.target_id is not None or command.expected_revision >= MAX_INTEGER
        or command.rules_version != INVENTORY_RULES_VERSION
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid inventory declaration")


def _string(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str):
        raise ContractError(ErrorCode.INVALID_COMMAND, f"invalid {key}")
    return value


def _integer(params: dict[str, Any], key: str) -> int:
    value = params.get(key)
    if type(value) is not int:
        raise ContractError(ErrorCode.INVALID_COMMAND, f"invalid {key}")
    return value


def _apply(state: Inventory, params: dict[str, Any]) -> Inventory:
    operation = params.get("operation")
    try:
        if operation == "place":
            placement = params.get("placement")
            if not isinstance(placement, str):
                raise ContractError(ErrorCode.INVALID_COMMAND, "invalid placement")
            container = params.get("container_id")
            if container is not None and not isinstance(container, str):
                raise ContractError(ErrorCode.INVALID_COMMAND, "invalid container")
            return state.place(
                _string(params, "owner_id"), _string(params, "item_id"),
                Placement(placement), container,
            )
        if operation == "damage":
            return state.damage(_string(params, "item_id"), _integer(params, "amount"))
        if operation == "repair":
            price = params.get("price_copper", 0)
            payee = params.get("payee")
            if type(price) is not int or (payee is not None and not isinstance(payee, str)):
                raise ContractError(ErrorCode.INVALID_COMMAND, "invalid repair terms")
            return state.repair(
                _string(params, "owner_id"), _string(params, "item_id"),
                _integer(params, "amount"), price_copper=price, payee=payee,
            )
        if operation == "transfer":
            item = params.get("item")
            if not isinstance(item, dict):
                raise ContractError(ErrorCode.INVALID_COMMAND, "invalid handoff")
            from ttrpg_engine.inventory import Handoff

            handoff = Handoff(_string(item, "item_id"), _integer(item, "quantity"),
                              item.get("split_id"))
            return state.transfer(
                _string(params, "trade_id"), _string(params, "owner_id"),
                _string(params, "recipient"), handoff,
            )
        raise ContractError(ErrorCode.INVALID_COMMAND, "unsupported inventory operation")
    except ContractError:
        raise
    except ValueError as error:
        raise ContractError(ErrorCode.ACTION_CONFLICT, str(error)) from error


def apply_inventory(
    repository: SQLiteRepository,
    command: Command,
    access: ActorAccess,
    load_state: InventoryLoader,
) -> dict[str, Any]:
    """Reserve, replay, apply one inventory operation, and commit atomically."""
    _authorize(command, access)
    params = command.parameters
    if not isinstance(params.get("operation"), str):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid inventory parameters")
    with repository.transaction() as tx:
        previous = tx.reserve(command)
        if previous is not None:
            return previous
        history = tx.events(command.campaign_id)
        state = load_state(command, history)
        updated = _apply(state, params)
        snapshot = updated.to_json()
        event = EventEnvelope(
            schema_version=1, event_id=uuid4().hex, campaign_id=command.campaign_id,
            sequence=command.expected_revision + 1, causation_id=None,
            actor_id=command.actor_id, rules_version=command.rules_version,
            in_world_time=history[-1].in_world_time if history else 0,
            visibility=command.visibility, receipt_id=None,
            event_type=EVENT_TYPE, rules_source=INVENTORY_RULES_SOURCE,
            payload={"operation": params["operation"], "snapshot": snapshot},
        )
        result = {
            "status": "committed", "event_id": event.event_id,
            "revision": event.sequence,
        }
        tx.commit_event_result(command, event, result)
        return result


def replay_inventory(history: tuple[EventEnvelope, ...], campaign_id: str) -> Inventory | None:
    """Return the latest committed inventory snapshot, or None if none exists."""
    latest: Inventory | None = None
    for event in history:
        if event.campaign_id != campaign_id or event.event_type != EVENT_TYPE:
            continue
        if event.rules_version != INVENTORY_RULES_VERSION or event.visibility != Visibility.SECRET:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "invalid inventory history")
        latest = Inventory.from_json(event.payload["snapshot"])
    return latest
