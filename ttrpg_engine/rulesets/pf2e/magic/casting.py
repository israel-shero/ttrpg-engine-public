"""Validate a trusted encounter snapshot before resolving a declared cast."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from ttrpg_engine.combat.encounter import ActionKind, ActionRule
from ttrpg_engine.randomness import DiceRollReceipt, roll_dice
from ttrpg_engine.rulesets.pf2e.checks import Modifier, PF2eCheckReceipt
from ttrpg_engine.rulesets.pf2e.checks.resolver import (
    resolve_pf2e_check,
    resolve_typed_modifiers,
)

from .model import (
    DEGREES,
    CastingMode,
    CastingState,
    Defense,
    MagicError,
    Spell,
    SpellKind,
    get_spell,
    require_id,
    require_int,
)

CAST_ACTION = "pf2e.cast-spell"
RULES_SOURCE = "Paizo Pathfinder Player Core (Remaster), pp. 297–303, 400–401, 415"


@dataclass(frozen=True, slots=True)
class CastIntent:
    spell_id: str
    target_id: str
    slot_id: str | None = None

    def __post_init__(self) -> None:
        require_id(self.spell_id, "spell ID")
        require_id(self.target_id, "target ID")
        if self.slot_id is not None:
            require_id(self.slot_id, "slot ID")


@dataclass(frozen=True, slots=True)
class SpellTarget:
    """Authoritative single-creature target, measured from the caster."""

    actor_id: str
    distance_feet: int
    armor_class: int
    fortitude: int
    reflex: int
    will: int
    targetable: bool = True
    save_modifiers: tuple[Modifier, ...] = ()

    def __post_init__(self) -> None:
        require_id(self.actor_id, "target ID")
        require_int(self.distance_feet, 0, 10_000_000, "target distance")
        require_int(self.armor_class, 0, 200, "target AC")
        for bonus in (self.fortitude, self.reflex, self.will):
            require_int(bonus, -10_000, 10_000, "target saving throw modifier")
        if type(self.targetable) is not bool:
            raise MagicError("invalid target eligibility")
        _validate_modifiers(self.save_modifiers)


@dataclass(frozen=True, slots=True)
class CastContext:
    """Current actor resources, turn budget, and spell-specific adjudications."""

    state: CastingState
    target: SpellTarget
    actions_remaining: int
    spell_attack: int
    spell_dc: int
    # A simulation adjudication fixed by the authoritative action handler.
    disrupted: bool = False
    attack_modifiers: tuple[Modifier, ...] = ()

    def __post_init__(self) -> None:
        require_int(self.actions_remaining, 0, 3, "actions remaining")
        require_int(self.spell_attack, -10_000, 10_000, "spell attack")
        require_int(self.spell_dc, 0, 200, "spell DC")
        if type(self.disrupted) is not bool:
            raise MagicError("invalid disruption")
        _validate_modifiers(self.attack_modifiers)


def _validate_modifiers(modifiers: tuple[Modifier, ...]) -> None:
    if not isinstance(modifiers, tuple) or len(modifiers) > 50:
        raise MagicError("invalid spell modifiers")
    resolve_typed_modifiers(0, modifiers)
    for modifier in modifiers:
        require_int(modifier.value, -10_000, 10_000, "modifier magnitude")


@dataclass(frozen=True, slots=True)
class ResourceUse:
    slot_id: str | None = None
    focus: bool = False

    def __post_init__(self) -> None:
        if type(self.focus) is not bool or (self.focus and self.slot_id is not None):
            raise MagicError("invalid spell resource use")
        if self.slot_id is not None:
            require_id(self.slot_id, "slot ID")

    def apply(self, state: CastingState) -> CastingState:
        """Apply a single committed expenditure to the preceding replay state."""
        if self.focus:
            if state.focus_points == 0:
                raise MagicError("no focus points remaining")
            return replace(state, focus_points=state.focus_points - 1)
        if self.slot_id is None:
            return state
        slots = tuple(replace(slot, spent=True) if slot.slot_id == self.slot_id else slot
                      for slot in state.slots)
        if slots == state.slots:
            raise MagicError("no unspent spell slot")
        return replace(state, slots=slots)


@dataclass(frozen=True, slots=True)
class CastResult:
    rank: int
    action: ActionRule
    attack: bool
    resource: ResourceUse
    disrupted: bool
    check: PF2eCheckReceipt | None
    damage_roll: DiceRollReceipt | None
    damage_type: str
    damage: int


def _select_resource(
    intent: CastIntent, state: CastingState, spell: Spell,
) -> tuple[int, ResourceUse]:
    if spell.kind is SpellKind.SLOT:
        slot = next((slot for slot in state.slots if slot.slot_id == intent.slot_id), None)
        if slot is None or slot.spent or slot.rank < spell.base_rank:
            raise MagicError("no eligible unspent slot")
        if state.mode is CastingMode.PREPARED:
            if slot.prepared_spell != spell.spell_id:
                raise MagicError("spell was not prepared in this slot")
        elif not any(entry.spell_id == spell.spell_id
                     and (entry.learned_rank == slot.rank or entry.signature)
                     for entry in state.repertoire):
            raise MagicError("spell is unavailable at this repertoire rank")
        return slot.rank, ResourceUse(slot.slot_id)
    if intent.slot_id is not None or state.automatic_rank < spell.base_rank:
        raise MagicError("invalid automatically heightened cast")
    if spell.kind is SpellKind.CANTRIP:
        if spell.spell_id not in state.cantrips:
            raise MagicError("cantrip is unavailable")
        return state.automatic_rank, ResourceUse()
    if spell.spell_id not in state.focus_spells or state.focus_points == 0:
        raise MagicError("focus spell unavailable")
    return state.automatic_rank, ResourceUse(focus=True)


def resolve_cast(
    intent: CastIntent, context: CastContext, spells: Mapping[str, Spell],
) -> CastResult:
    """Resolve inside the caller's pending transaction, before publication."""
    spell = get_spell(spells, intent.spell_id, context.state)
    rank, resource = _select_resource(intent, context.state, spell)
    target = context.target
    if (target.actor_id != intent.target_id or not target.targetable
            or target.distance_feet > spell.range_feet):
        raise MagicError("target unavailable")
    if spell.actions > context.actions_remaining:
        raise MagicError("insufficient actions")
    expression = spell.damage.expression(rank, spell.base_rank)
    action = ActionRule(CAST_ACTION, ActionKind.ACTION, spell.actions)
    attack = spell.defense is Defense.AC
    if context.disrupted:
        return CastResult(rank, action, attack, resource, True, None, None,
                          spell.damage.damage_type, 0)

    if attack:
        check = resolve_pf2e_check(dc=target.armor_class, base_modifier=context.spell_attack,
                                  modifiers=context.attack_modifiers)
    else:
        check = resolve_pf2e_check(dc=context.spell_dc,
                                  base_modifier=getattr(target, spell.defense.value),
                                  modifiers=target.save_modifiers)
    multiplier = spell.damage_multipliers[DEGREES.index(check.final_degree)]
    damage_roll = roll_dice(expression) if multiplier else None
    damage = damage_roll.total * multiplier // 2 if damage_roll is not None else 0
    return CastResult(rank, action, attack, resource, False, check, damage_roll,
                      spell.damage.damage_type, damage)
