"""One persistent command service that routes typed commands to domain handlers.

The service API submits a :class:`~ttrpg_engine.contracts.Command` and expects a
single ``execute`` entry point. This module binds that entry point to the
authoritative domain handlers (checks, encounters, combat actions, casting,
clock and inventory) so every command shares one reservation, atomic commit and
replay path. Handlers are registered per action; an unknown or unsupported
action is rejected before any randomness or resource is consumed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import (
    Command,
    ContractError,
    ErrorCode,
    MechanicalKind,
    classify_mechanical_action,
    classify_mechanical_event,
)

# A handler performs the full reserve/resolve/commit cycle for one action and
# returns the caller-safe result. It must not draw randomness or mutate state
# before the command is validated and reserved.
Handler = Callable[[Command, ActorAccess], dict[str, Any]]


class PersistentCommandService:
    """Route each command to its registered authoritative handler.

    The service owns no campaign state itself; handlers close over the trusted
    repository and any server-side context (grants, battlefields, spell
    repertoires). Registration is explicit so no action is reachable without an
    authoritative implementation.
    """

    def __init__(self, handlers: Mapping[str, Handler] | None = None):
        self._handlers: dict[str, Handler] = dict(handlers or {})

    def register(self, action: str, handler: Handler) -> None:
        if not isinstance(action, str) or not action:
            raise ContractError(ErrorCode.INVALID_COMMAND, "invalid action registration")
        if action in self._handlers:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "action already registered")
        self._handlers[action] = handler

    @property
    def actions(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def execute(self, command: Command, *, access: ActorAccess) -> dict[str, Any]:
        """Validate the action is supported, then run its authoritative handler.

        Unsupported actions raise ``INVALID_COMMAND`` before any handler runs, so
        an illegal command consumes no randomness or resources.
        """
        kind = classify_mechanical_action(command.action)
        if command.action in ("encounter.act", "encounter.use_ready"):
            kind = classify_mechanical_event(command.action, command.action, command.parameters)
        if kind is MechanicalKind.UNKNOWN:
            raise ContractError(ErrorCode.INVALID_COMMAND, "unsupported command")
        handler = self._handlers.get(command.action)
        if handler is None:
            raise ContractError(ErrorCode.INVALID_COMMAND, "unsupported command")
        return handler(command, access)


def check_handler(commands: Any, grant: Callable[[Command], Any]) -> Handler:
    """Bind a granted PF2e check to the durable command path."""

    def handle(command: Command, access: ActorAccess) -> dict[str, Any]:
        slot = grant(command)
        if slot is None:
            raise ContractError(ErrorCode.FORBIDDEN, "action unavailable")
        return commands.resolve(commands.declare(command, slot, access), access)

    return handle


def encounter_start_handler(repository: Any, participants: tuple[Any, ...]) -> Handler:
    """Bind encounter start (initiative draw) to the durable command path."""
    from ttrpg_engine.combat.encounter import start_encounter

    def handle(command: Command, access: ActorAccess) -> dict[str, Any]:
        return start_encounter(repository, command, access, participants)

    return handle


def strike_handler(
    repository: Any, battlefield: Any,
    pending: Callable[[Command], tuple[Any, ...]] | None = None,
) -> Handler:
    """Bind a melee Strike to the durable command path.

    ``pending`` supplies the uncommitted encounter transitions (for example a
    staged begin-turn) that must be applied before the Strike resolves.
    """
    from ttrpg_engine.combat.actions import strike

    def handle(command: Command, access: ActorAccess) -> dict[str, Any]:
        staged = pending(command) if pending is not None else ()
        return strike(repository, command, access, battlefield, pending=staged)

    return handle


def cast_handler(repository: Any, spells: Mapping[str, Any], load_context: Any) -> Handler:
    """Bind a spell cast to the durable command path."""
    from ttrpg_engine.rulesets.pf2e.magic.service import cast_spell

    def handle(command: Command, access: ActorAccess) -> dict[str, Any]:
        return cast_spell(repository, command, access, spells, load_context)

    return handle


def clock_handler(repository: Any) -> Handler:
    """Bind one authorized clock step to the durable command path."""
    from ttrpg_engine.commands.clock import advance_clock

    def handle(command: Command, access: ActorAccess) -> dict[str, Any]:
        return advance_clock(repository, command, access)

    return handle


def inventory_handler(repository: Any, load_state: Any) -> Handler:
    """Bind one inventory operation to the durable command path."""
    from ttrpg_engine.commands.inventory import apply_inventory

    def handle(command: Command, access: ActorAccess) -> dict[str, Any]:
        return apply_inventory(repository, command, access, load_state)

    return handle
