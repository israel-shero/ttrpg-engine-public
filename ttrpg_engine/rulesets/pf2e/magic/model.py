"""PF2e Remaster spell definitions and immutable casting resources."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from ttrpg_engine.contracts import IDENTIFIER
from ttrpg_engine.randomness import parse_dice_expression
from ttrpg_engine.rulesets.pf2e.checks import DegreeOfSuccess


class MagicError(ValueError):
    """Invalid or unsupported spell mechanics."""


class Tradition(StrEnum):
    ARCANE = "arcane"
    DIVINE = "divine"
    OCCULT = "occult"
    PRIMAL = "primal"


class CastingMode(StrEnum):
    PREPARED = "prepared"
    SPONTANEOUS = "spontaneous"


class SpellKind(StrEnum):
    SLOT = "slot"
    FOCUS = "focus"
    CANTRIP = "cantrip"


class Defense(StrEnum):
    AC = "ac"
    FORTITUDE = "fortitude"
    REFLEX = "reflex"
    WILL = "will"


DEGREES: tuple[DegreeOfSuccess, ...] = (
    "critical_failure", "failure", "success", "critical_success",
)
ATTACK_DAMAGE = (0, 0, 2, 4)
BASIC_SAVE_DAMAGE = (4, 2, 1, 0)


def require_id(value: object, field: str) -> None:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise MagicError(f"invalid {field}")


def require_int(value: object, minimum: int, maximum: int, field: str) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise MagicError(f"invalid {field}")


@dataclass(frozen=True, slots=True)
class Damage:
    """Single-type instantaneous damage with interval-based heightening."""

    damage_type: str
    dice: int
    sides: int
    added_dice: int = 0
    interval: int = 1

    def __post_init__(self) -> None:
        require_id(self.damage_type, "damage type")
        require_int(self.dice, 1, 100, "base dice")
        require_int(self.sides, 2, 1000, "die sides")
        require_int(self.added_dice, 0, 100, "heightened dice")
        require_int(self.interval, 1, 10, "heightening interval")

    def expression(self, rank: int, base_rank: int) -> str:
        return f"{self.dice + (rank - base_rank) // self.interval * self.added_dice}d{self.sides}"


@dataclass(frozen=True, slots=True)
class Spell:
    """A supported implementation supplied by the installed rules library."""

    spell_id: str
    traditions: frozenset[Tradition]
    kind: SpellKind
    base_rank: int
    actions: int
    range_feet: int
    defense: Defense
    damage: Damage
    basic_save: bool = False
    # Per-degree damage, in half-damage units, for a non-basic save only.
    save_damage: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        require_id(self.spell_id, "spell ID")
        require_int(self.base_rank, 1, 10, "base rank")
        require_int(self.actions, 1, 3, "action cost")
        require_int(self.range_feet, 0, 10_000, "spell range")
        if (not isinstance(self.traditions, frozenset) or not self.traditions
                or any(not isinstance(tradition, Tradition) for tradition in self.traditions)
                or not isinstance(self.kind, SpellKind)
                or not isinstance(self.defense, Defense)
                or not isinstance(self.damage, Damage)
                or type(self.basic_save) is not bool):
            raise MagicError("invalid spell definition")
        if self.defense is Defense.AC or self.basic_save:
            if self.save_damage is not None or (self.defense is Defense.AC and self.basic_save):
                raise MagicError("invalid attack or basic-save damage")
        elif (not isinstance(self.save_damage, tuple) or len(self.save_damage) != len(DEGREES)
                or any(type(multiplier) is not int or multiplier not in (0, 1, 2, 4)
                       for multiplier in self.save_damage)):
            raise MagicError("unsupported saving throw effect")
        parse_dice_expression(self.damage.expression(10, self.base_rank))

    @property
    def damage_multipliers(self) -> tuple[int, ...]:
        if self.defense is Defense.AC:
            return ATTACK_DAMAGE
        return BASIC_SAVE_DAMAGE if self.save_damage is None else self.save_damage


@dataclass(frozen=True, slots=True)
class Slot:
    slot_id: str
    rank: int
    prepared_spell: str | None = None
    spent: bool = False

    def __post_init__(self) -> None:
        require_id(self.slot_id, "slot ID")
        require_int(self.rank, 1, 10, "slot rank")
        if self.prepared_spell is not None:
            require_id(self.prepared_spell, "prepared spell ID")
        if type(self.spent) is not bool:
            raise MagicError("invalid spent state")


@dataclass(frozen=True, slots=True)
class RepertoireSpell:
    spell_id: str
    learned_rank: int
    signature: bool = False

    def __post_init__(self) -> None:
        require_id(self.spell_id, "repertoire spell ID")
        require_int(self.learned_rank, 1, 10, "learned rank")
        if type(self.signature) is not bool:
            raise MagicError("invalid signature spell")


@dataclass(frozen=True, slots=True)
class CastingState:
    """Casting entry plus the current focus pool supplied by the actor snapshot."""

    tradition: Tradition
    mode: CastingMode
    level: int
    slots: tuple[Slot, ...] = ()
    cantrips: frozenset[str] = frozenset()
    focus_spells: frozenset[str] = frozenset()
    focus_points: int = 0
    focus_maximum: int = 0
    repertoire: tuple[RepertoireSpell, ...] = ()
    prepared_access: frozenset[str] = frozenset()
    cantrip_limit: int = 0
    preparation_day: int = -1
    refocused_through: int = -1

    def __post_init__(self) -> None:
        require_int(self.level, 1, 20, "caster level")
        require_int(self.focus_maximum, 0, 3, "focus maximum")
        require_int(self.focus_points, 0, self.focus_maximum, "focus points")
        require_int(self.cantrip_limit, 0, 100, "cantrip limit")
        if (not isinstance(self.mode, CastingMode) or not isinstance(self.tradition, Tradition)
                or not isinstance(self.slots, tuple) or not isinstance(self.repertoire, tuple)
                or any(not isinstance(slot, Slot) for slot in self.slots)
                or any(not isinstance(entry, RepertoireSpell) for entry in self.repertoire)
                or len({slot.slot_id for slot in self.slots}) != len(self.slots)
                or len({(entry.spell_id, entry.learned_rank)
                        for entry in self.repertoire}) != len(self.repertoire)):
            raise MagicError("invalid casting entry")
        for spell_ids in (self.cantrips, self.focus_spells, self.prepared_access):
            if not isinstance(spell_ids, frozenset):
                raise MagicError("spell lists must be immutable")
            for spell_id in spell_ids:
                require_id(spell_id, "spell ID")
        if self.mode is CastingMode.PREPARED:
            if (self.repertoire or len(self.cantrips) > self.cantrip_limit
                    or not self.cantrips <= self.prepared_access
                    or any(slot.prepared_spell is not None
                           and slot.prepared_spell not in self.prepared_access
                           for slot in self.slots)):
                raise MagicError("invalid prepared spell allotment")
        elif self.prepared_access or any(slot.prepared_spell is not None for slot in self.slots):
            raise MagicError("spontaneous entries cannot prepare spells")

    @property
    def automatic_rank(self) -> int:
        return (self.level + 1) // 2


def get_spell(spells: Mapping[str, Spell], spell_id: str, state: CastingState) -> Spell:
    require_id(spell_id, "spell ID")
    spell = spells.get(spell_id)
    if spell is None or spell.spell_id != spell_id:
        raise MagicError("unsupported spell")
    if state.tradition not in spell.traditions:
        raise MagicError("spell unavailable in this tradition")
    return spell


def daily_prepare(
    state: CastingState,
    spells: Mapping[str, Spell],
    *,
    day: int,
    prepared_slots: Mapping[str, str] | None = None,
    prepared_cantrips: frozenset[str] | None = None,
) -> CastingState:
    """Apply an authorized daily preparation after qualifying rest."""
    if type(day) is not int or day < 0 or day <= state.preparation_day:
        raise MagicError("daily preparation already applied or invalid")
    if state.mode is CastingMode.SPONTANEOUS:
        if prepared_slots is not None or prepared_cantrips is not None:
            raise MagicError("spontaneous entries cannot prepare spells")
        slots = tuple(replace(slot, spent=False) for slot in state.slots)
        cantrips = state.cantrips
    else:
        selection = prepared_slots if prepared_slots is not None else {
            slot.slot_id: slot.prepared_spell for slot in state.slots
            if slot.prepared_spell is not None
        }
        cantrips = state.cantrips if prepared_cantrips is None else prepared_cantrips
        if (not isinstance(cantrips, frozenset) or len(cantrips) > state.cantrip_limit
                or not cantrips <= state.prepared_access
                or not selection.keys() <= {slot.slot_id for slot in state.slots}):
            raise MagicError("invalid daily spell allotment")
        for spell_id in cantrips:
            spell = get_spell(spells, spell_id, state)
            if spell.kind is not SpellKind.CANTRIP or spell.base_rank > state.automatic_rank:
                raise MagicError("invalid prepared cantrip")
        for slot in state.slots:
            if slot.slot_id in selection:
                spell = get_spell(spells, selection[slot.slot_id], state)
                if (spell.kind is not SpellKind.SLOT or spell.base_rank > slot.rank
                        or spell.spell_id not in state.prepared_access):
                    raise MagicError("invalid spell for preparation slot")
        slots = tuple(Slot(slot.slot_id, slot.rank, selection.get(slot.slot_id))
                      for slot in state.slots)
    return replace(state, slots=slots, cantrips=cantrips, focus_points=state.focus_maximum,
                   preparation_day=day)


def refocus(state: CastingState, *, started_at: int, ended_at: int) -> CastingState:
    """Apply a qualifying, completed Refocus interval measured in world minutes."""
    if (type(started_at) is not int or type(ended_at) is not int
            or started_at < 0 or started_at < state.refocused_through
            or ended_at - started_at < 10 or state.focus_points >= state.focus_maximum):
        raise MagicError("invalid Refocus completion")
    return replace(state, focus_points=state.focus_points + 1, refocused_through=ended_at)
