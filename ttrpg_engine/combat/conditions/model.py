"""Replayable PF2e Remaster conditions, dying, healing, and immunity state."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER, ContractError, ErrorCode
from ttrpg_engine.events import EventEnvelope

RULES_SOURCE = "Pathfinder Player Core, pp. 410–414, 442–445, 248 (PF2e Remaster)"
EVENT_PREFIX = "combat.condition."
TREAT_WOUNDS_IMMUNITY_SECONDS = 3600


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(ErrorCode.ACTION_CONFLICT, message)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class ConditionInstance:
    """A single active condition instance on an actor."""

    name: str
    value: int | None = None
    duration_rounds: int | None = None
    expires_on_turn: str | None = None  # "start" | "end" | None
    source_actor_id: str | None = None

    def __post_init__(self) -> None:
        _require(_identifier(self.name), "invalid condition name")
        if self.value is not None:
            _require(type(self.value) is int and 1 <= self.value <= 100, "invalid condition value")
        if self.duration_rounds is not None:
            _require(type(self.duration_rounds) is int and 1 <= self.duration_rounds <= 10_000, "invalid duration")
        if self.expires_on_turn is not None:
            _require(self.expires_on_turn in ("start", "end"), "invalid expires_on_turn")
        if self.source_actor_id is not None:
            _require(_identifier(self.source_actor_id), "invalid source_actor_id")


@dataclass(frozen=True, slots=True)
class ActorHealthState:
    """Authoritative health, dying/wounded, conditions, and immunity state for an actor."""

    actor_id: str
    max_hp: int
    current_hp: int
    temp_hp: int = 0
    dead: bool = False
    treat_wounds_immune_until: int | None = None
    conditions: Mapping[str, tuple[ConditionInstance, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        _require(_identifier(self.actor_id), "invalid actor_id")
        _require(type(self.max_hp) is int and 1 <= self.max_hp <= MAX_INTEGER, "invalid max_hp")
        _require(
            type(self.current_hp) is int and 0 <= self.current_hp <= self.max_hp,
            "current_hp must be between 0 and max_hp",
        )
        _require(type(self.temp_hp) is int and 0 <= self.temp_hp <= MAX_INTEGER, "invalid temp_hp")
        _require(type(self.dead) is bool, "invalid dead flag")
        if self.treat_wounds_immune_until is not None:
            _require(
                type(self.treat_wounds_immune_until) is int and 0 <= self.treat_wounds_immune_until <= MAX_INTEGER,
                "invalid treat_wounds_immune_until",
            )
        if not isinstance(self.conditions, MappingProxyType):
            normalized = {k: tuple(v) for k, v in self.conditions.items() if v}
            object.__setattr__(self, "conditions", MappingProxyType(normalized))

    def condition_value(self, name: str) -> int:
        """Return the effective (highest) value of a condition, or 0 if absent."""
        instances = self.conditions.get(name, ())
        if not instances:
            return 0
        values = [inst.value for inst in instances if inst.value is not None]
        return max(values) if values else 1

    def has_condition(self, name: str) -> bool:
        return bool(self.conditions.get(name))

    def max_dying(self) -> int:
        return max(1, 4 - self.condition_value("doomed"))


@dataclass(frozen=True, slots=True)
class ConditionState:
    """Campaign-scoped map of actor_id -> ActorHealthState."""

    actors: Mapping[str, ActorHealthState] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.actors, MappingProxyType):
            object.__setattr__(self, "actors", MappingProxyType(dict(self.actors)))

    def actor(self, actor_id: str) -> ActorHealthState:
        _require(actor_id in self.actors, f"unknown actor: {actor_id}")
        return self.actors[actor_id]


def _with_actor(state: ConditionState, actor: ActorHealthState) -> ConditionState:
    updated = dict(state.actors)
    updated[actor.actor_id] = actor
    return ConditionState(actors=MappingProxyType(updated))


def _set_condition(
    actor: ActorHealthState,
    instance: ConditionInstance,
) -> ActorHealthState:
    """Add or update a condition instance. Non-stacking: keeps highest value; replaces same-source."""
    conds = {k: list(v) for k, v in actor.conditions.items()}
    existing = conds.get(instance.name, [])
    # Remove any existing instance from the same source (or all if source is None and valued)
    if instance.source_actor_id is not None:
        existing = [c for c in existing if c.source_actor_id != instance.source_actor_id]
    elif instance.value is not None:
        # For intrinsic conditions like dying, wounded, frightened without source, replace lower/equal
        existing = []
    existing.append(instance)
    conds[instance.name] = existing
    return replace(actor, conditions=MappingProxyType({k: tuple(v) for k, v in conds.items() if v}))


def _remove_condition(actor: ActorHealthState, name: str) -> ActorHealthState:
    if name not in actor.conditions:
        return actor
    conds = {k: v for k, v in actor.conditions.items() if k != name}
    return replace(actor, conditions=MappingProxyType(conds))


def _apply_damage_to_actor(
    actor: ActorHealthState,
    amount: int,
    *,
    critical: bool = False,
    nonlethal: bool = False,
) -> ActorHealthState:
    _require(type(amount) is int and amount >= 0, "damage amount must be non-negative")
    if actor.dead or amount == 0:
        return actor

    remaining = amount
    temp_hp = actor.temp_hp
    if temp_hp > 0:
        absorbed = min(temp_hp, remaining)
        temp_hp -= absorbed
        remaining -= absorbed

    was_at_zero = actor.current_hp == 0
    new_hp = max(0, actor.current_hp - remaining)
    updated = replace(actor, current_hp=new_hp, temp_hp=temp_hp)

    if new_hp == 0 and remaining > 0:
        if nonlethal and not was_at_zero:
            updated = _set_condition(updated, ConditionInstance(name="unconscious"))
        else:
            inc = 2 if critical else 1
            if updated.has_condition("dying"):
                new_dying = updated.condition_value("dying") + inc
            else:
                wounded = updated.condition_value("wounded")
                new_dying = inc + wounded
                updated = _set_condition(updated, ConditionInstance(name="unconscious"))
            if new_dying >= updated.max_dying():
                updated = _remove_condition(updated, "dying")
                updated = replace(updated, dead=True)
            else:
                updated = _set_condition(updated, ConditionInstance(name="dying", value=new_dying))
    return updated


def _apply_healing_to_actor(
    actor: ActorHealthState,
    amount: int,
    *,
    remove_wounded: bool = False,
) -> ActorHealthState:
    _require(type(amount) is int and amount >= 0, "healing amount must be non-negative")
    _require(not actor.dead, "cannot heal a dead actor")
    new_hp = min(actor.max_hp, actor.current_hp + amount)
    updated = replace(actor, current_hp=new_hp)
    if new_hp > 0:
        updated = _remove_condition(updated, "dying")
        updated = _remove_condition(updated, "unconscious")
    if remove_wounded:
        updated = _remove_condition(updated, "wounded")
    return updated


def _stabilize_actor(actor: ActorHealthState) -> ActorHealthState:
    if actor.dead or not actor.has_condition("dying"):
        return actor
    wounded = actor.condition_value("wounded") + 1
    updated = _remove_condition(actor, "dying")
    updated = _set_condition(updated, ConditionInstance(name="wounded", value=wounded))
    return updated


def _advance_turn_for_actor(actor: ActorHealthState, phase: str) -> ActorHealthState:
    _require(phase in ("start", "end"), "phase must be 'start' or 'end'")
    updated = actor
    new_conds: dict[str, tuple[ConditionInstance, ...]] = {}
    for name, instances in updated.conditions.items():
        kept: list[ConditionInstance] = []
        for inst in instances:
            if name == "frightened" and phase == "end":
                if inst.value is not None and inst.value > 1:
                    kept.append(replace(inst, value=inst.value - 1))
                # else: frightened 1 -> 0, removed
                continue
            if inst.duration_rounds is not None and (inst.expires_on_turn is None or inst.expires_on_turn == phase):
                if inst.duration_rounds > 1:
                    kept.append(replace(inst, duration_rounds=inst.duration_rounds - 1))
                # else: duration 1 -> 0, expired
                continue
            kept.append(inst)
        if kept:
            new_conds[name] = tuple(kept)
    return replace(updated, conditions=MappingProxyType(new_conds))


def apply_condition_event(state: ConditionState, event: EventEnvelope) -> ConditionState:
    """Pure reducer applying a trusted condition/health EventEnvelope."""
    etype = event.event_type
    payload: Mapping[str, Any] = event.payload

    if etype == "combat.condition.register_actor":
        actor = ActorHealthState(
            actor_id=payload["actor_id"],
            max_hp=payload["max_hp"],
            current_hp=payload.get("current_hp", payload["max_hp"]),
            temp_hp=payload.get("temp_hp", 0),
        )
        return _with_actor(state, actor)

    actor_id = payload["actor_id"]
    actor = state.actor(actor_id)

    if etype == "combat.condition.apply":
        inst = ConditionInstance(
            name=payload["name"],
            value=payload.get("value"),
            duration_rounds=payload.get("duration_rounds"),
            expires_on_turn=payload.get("expires_on_turn"),
            source_actor_id=payload.get("source_actor_id"),
        )
        return _with_actor(state, _set_condition(actor, inst))

    if etype == "combat.condition.remove":
        return _with_actor(state, _remove_condition(actor, payload["name"]))

    if etype == "combat.condition.advance_turn":
        return _with_actor(state, _advance_turn_for_actor(actor, payload["phase"]))

    if etype == "combat.condition.damage":
        updated = _apply_damage_to_actor(
            actor,
            payload["amount"],
            critical=payload.get("critical", False),
            nonlethal=payload.get("nonlethal", False),
        )
        return _with_actor(state, updated)

    if etype == "combat.condition.heal":
        updated = _apply_healing_to_actor(
            actor,
            payload["amount"],
            remove_wounded=payload.get("remove_wounded", False),
        )
        return _with_actor(state, updated)

    if etype == "combat.condition.stabilize":
        return _with_actor(state, _stabilize_actor(actor))

    if etype == "combat.condition.recovery":
        delta = payload["dying_delta"]
        if delta < 0:
            new_dying = actor.condition_value("dying") + delta
            if new_dying <= 0:
                updated = _stabilize_actor(actor)
            else:
                updated = _set_condition(actor, ConditionInstance(name="dying", value=new_dying))
        elif delta > 0:
            new_dying = actor.condition_value("dying") + delta
            if new_dying >= actor.max_dying():
                updated = _remove_condition(actor, "dying")
                updated = replace(updated, dead=True)
            else:
                updated = _set_condition(actor, ConditionInstance(name="dying", value=new_dying))
        else:
            updated = actor
        return _with_actor(state, updated)

    if etype == "combat.condition.treat_wounds":
        immune_until = payload["immune_until"]
        updated = replace(actor, treat_wounds_immune_until=immune_until)
        heal_amount = payload.get("heal_amount", 0)
        damage_amount = payload.get("damage_amount", 0)
        if heal_amount > 0:
            updated = _apply_healing_to_actor(
                updated,
                heal_amount,
                remove_wounded=payload.get("remove_wounded", False),
            )
        elif damage_amount > 0:
            updated = _apply_damage_to_actor(updated, damage_amount)
        return _with_actor(state, updated)

    raise ContractError(ErrorCode.ACTION_CONFLICT, f"unsupported condition event: {etype}")


def replay_condition_events(events: Iterable[EventEnvelope], initial: ConditionState | None = None) -> ConditionState:
    """Deterministically replay condition events without invoking RNG."""
    state = initial or ConditionState()
    for event in events:
        state = apply_condition_event(state, event)
    return state
