"""Trusted service operations for PF2e conditions, recovery checks, and Treat Wounds."""

from __future__ import annotations

from dataclasses import dataclass

from ttrpg_engine.combat.conditions.model import (
    TREAT_WOUNDS_IMMUNITY_SECONDS,
    ActorHealthState,
    ConditionInstance,
    ConditionState,
    _advance_turn_for_actor,
    _apply_damage_to_actor,
    _apply_healing_to_actor,
    _remove_condition,
    _require,
    _set_condition,
    _stabilize_actor,
    _with_actor,
)
from ttrpg_engine.contracts import ContractError, ErrorCode
from ttrpg_engine.randomness import RandomnessSource, roll_dice
from ttrpg_engine.randomness.dice import _roll_dice
from ttrpg_engine.rulesets.pf2e.checks import DegreeOfSuccess, resolve_pf2e_check


def _degree_from_d20(die: int, modifier: int, dc: int) -> tuple[int, DegreeOfSuccess]:
    total = die + modifier
    if total >= dc + 10:
        step = 3
    elif total >= dc:
        step = 2
    elif total <= dc - 10:
        step = 0
    else:
        step = 1
    if die == 20:
        step = min(3, step + 1)
    elif die == 1:
        step = max(0, step - 1)
    degrees: tuple[DegreeOfSuccess, ...] = (
        "critical_failure",
        "failure",
        "success",
        "critical_success",
    )
    return total, degrees[step]


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    actor_id: str
    dc: int
    die: int
    degree: DegreeOfSuccess
    dying_delta: int
    stabilized: bool
    dead: bool
    state: ConditionState


@dataclass(frozen=True, slots=True)
class TreatWoundsOutcome:
    actor_id: str
    dc: int
    die: int
    total: int
    degree: DegreeOfSuccess
    healed: int
    damaged: int
    wounded_removed: bool
    immune_until: int
    state: ConditionState


def register_actor(
    state: ConditionState,
    actor_id: str,
    max_hp: int,
    current_hp: int | None = None,
    temp_hp: int = 0,
) -> ConditionState:
    actor = ActorHealthState(
        actor_id=actor_id,
        max_hp=max_hp,
        current_hp=max_hp if current_hp is None else current_hp,
        temp_hp=temp_hp,
    )
    return _with_actor(state, actor)


def apply_condition(state: ConditionState, actor_id: str, instance: ConditionInstance) -> ConditionState:
    actor = state.actor(actor_id)
    return _with_actor(state, _set_condition(actor, instance))


def remove_condition(state: ConditionState, actor_id: str, name: str) -> ConditionState:
    actor = state.actor(actor_id)
    return _with_actor(state, _remove_condition(actor, name))


def advance_turn_conditions(state: ConditionState, actor_id: str, phase: str) -> ConditionState:
    actor = state.actor(actor_id)
    return _with_actor(state, _advance_turn_for_actor(actor, phase))


def apply_damage(
    state: ConditionState,
    actor_id: str,
    amount: int,
    *,
    critical: bool = False,
    nonlethal: bool = False,
) -> ConditionState:
    actor = state.actor(actor_id)
    return _with_actor(state, _apply_damage_to_actor(actor, amount, critical=critical, nonlethal=nonlethal))


def apply_healing(
    state: ConditionState,
    actor_id: str,
    amount: int,
    *,
    remove_wounded: bool = False,
) -> ConditionState:
    actor = state.actor(actor_id)
    return _with_actor(state, _apply_healing_to_actor(actor, amount, remove_wounded=remove_wounded))


def stabilize(state: ConditionState, actor_id: str) -> ConditionState:
    actor = state.actor(actor_id)
    return _with_actor(state, _stabilize_actor(actor))


def resolve_recovery_check(
    state: ConditionState,
    actor_id: str,
    *,
    rng: RandomnessSource | None = None,
) -> RecoveryOutcome:
    """Resolve a PF2e recovery flat check (DC 10 + dying) at the start of a dying actor's turn."""
    actor = state.actor(actor_id)
    _require(not actor.dead, "dead actor cannot make recovery checks")
    _require(actor.has_condition("dying"), "actor is not dying")

    dying_val = actor.condition_value("dying")
    dc = 10 + dying_val
    if rng is None:
        check = resolve_pf2e_check(dc=dc, base_modifier=0)
        die = check.selected_die
        degree = check.final_degree
    else:
        die = _roll_dice("1d20", rng).total
        _, degree = _degree_from_d20(die, 0, dc)

    if degree == "critical_success":
        delta = -2
    elif degree == "success":
        delta = -1
    elif degree == "failure":
        delta = 1
    else:
        delta = 2

    new_dying = dying_val + delta
    stabilized = False
    dead = False
    if new_dying <= 0:
        updated = _stabilize_actor(actor)
        stabilized = True
    elif new_dying >= actor.max_dying():
        updated = _remove_condition(actor, "dying")
        updated = ActorHealthState(
            actor_id=updated.actor_id,
            max_hp=updated.max_hp,
            current_hp=updated.current_hp,
            temp_hp=updated.temp_hp,
            dead=True,
            treat_wounds_immune_until=updated.treat_wounds_immune_until,
            conditions=updated.conditions,
        )
        dead = True
    else:
        updated = _set_condition(actor, ConditionInstance(name="dying", value=new_dying))

    next_state = _with_actor(state, updated)
    return RecoveryOutcome(
        actor_id=actor_id,
        dc=dc,
        die=die,
        degree=degree,
        dying_delta=delta,
        stabilized=stabilized,
        dead=dead,
        state=next_state,
    )


def resolve_treat_wounds(
    state: ConditionState,
    actor_id: str,
    *,
    medicine_modifier: int,
    dc: int = 15,
    in_world_time: int,
    rng: RandomnessSource | None = None,
) -> TreatWoundsOutcome:
    """Resolve Treat Wounds with 1-hour immunity clock and restorative caps."""
    actor = state.actor(actor_id)
    _require(not actor.dead, "cannot treat wounds on a dead actor")
    _require(type(in_world_time) is int and in_world_time >= 0, "invalid in_world_time")
    if actor.treat_wounds_immune_until is not None and in_world_time < actor.treat_wounds_immune_until:
        raise ContractError(
            ErrorCode.ACTION_CONFLICT,
            f"actor {actor_id} is immune to Treat Wounds until {actor.treat_wounds_immune_until}",
        )

    if rng is None:
        check = resolve_pf2e_check(dc=dc, base_modifier=medicine_modifier)
        die = check.selected_die
        total = check.total
        degree = check.final_degree
    else:
        die = _roll_dice("1d20", rng).total
        total, degree = _degree_from_d20(die, medicine_modifier, dc)

    healed = 0
    damaged = 0
    wounded_removed = False
    if degree == "critical_success":
        healed = (roll_dice("4d8") if rng is None else _roll_dice("4d8", rng)).total
        wounded_removed = True
    elif degree == "success":
        healed = (roll_dice("2d8") if rng is None else _roll_dice("2d8", rng)).total
        wounded_removed = True
    elif degree == "critical_failure":
        damaged = (roll_dice("1d8") if rng is None else _roll_dice("1d8", rng)).total

    immune_until = in_world_time + TREAT_WOUNDS_IMMUNITY_SECONDS
    updated = ActorHealthState(
        actor_id=actor.actor_id,
        max_hp=actor.max_hp,
        current_hp=actor.current_hp,
        temp_hp=actor.temp_hp,
        dead=actor.dead,
        treat_wounds_immune_until=immune_until,
        conditions=actor.conditions,
    )
    if healed > 0:
        updated = _apply_healing_to_actor(updated, healed, remove_wounded=wounded_removed)
    elif damaged > 0:
        updated = _apply_damage_to_actor(updated, damaged)

    next_state = _with_actor(state, updated)
    return TreatWoundsOutcome(
        actor_id=actor_id,
        dc=dc,
        die=die,
        total=total,
        degree=degree,
        healed=healed,
        damaged=damaged,
        wounded_removed=wounded_removed,
        immune_until=immune_until,
        state=next_state,
    )
