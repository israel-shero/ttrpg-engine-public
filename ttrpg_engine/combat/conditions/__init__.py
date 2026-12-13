"""PF2e Remaster conditions, dying/wounded, recovery, and Treat Wounds."""

from ttrpg_engine.combat.conditions.model import (
    EVENT_PREFIX,
    RULES_SOURCE,
    TREAT_WOUNDS_IMMUNITY_SECONDS,
    ActorHealthState,
    ConditionInstance,
    ConditionState,
    apply_condition_event,
    replay_condition_events,
)
from ttrpg_engine.combat.conditions.service import (
    RecoveryOutcome,
    TreatWoundsOutcome,
    advance_turn_conditions,
    apply_condition,
    apply_damage,
    apply_healing,
    register_actor,
    remove_condition,
    resolve_recovery_check,
    resolve_treat_wounds,
    stabilize,
)

__all__ = [
    "ActorHealthState",
    "ConditionInstance",
    "ConditionState",
    "EVENT_PREFIX",
    "RULES_SOURCE",
    "RecoveryOutcome",
    "TREAT_WOUNDS_IMMUNITY_SECONDS",
    "TreatWoundsOutcome",
    "advance_turn_conditions",
    "apply_condition",
    "apply_condition_event",
    "apply_damage",
    "apply_healing",
    "register_actor",
    "remove_condition",
    "replay_condition_events",
    "resolve_recovery_check",
    "resolve_treat_wounds",
    "stabilize",
]
