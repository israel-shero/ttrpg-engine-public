"""PF2e Remaster Fighter class features.

Implements Sudden Charge, Double Slice, Reactive Strike, and shield actions.
Mechanics reference Pathfinder Player Core (first printing, Fall 2024 errata).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ttrpg_engine.contracts import IDENTIFIER
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION


class FighterFeatureError(ValueError):
    """Invalid or unsupported Fighter feature."""


class FighterFeature(StrEnum):
    """Fighter class features."""

    SUDDEN_CHARGE = "sudden_charge"
    DOUBLE_SLICE = "double_slice"
    REACTIVE_STRIKE = "reactive_strike"
    SHIELD_RAISE = "shield_raise"
    SHIELD_BLOCK = "shield_block"


def require_id(value: object, field: str) -> None:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise FighterFeatureError(f"invalid {field}")


def require_int(value: object, minimum: int, maximum: int, field: str) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise FighterFeatureError(f"invalid {field}")


@dataclass(frozen=True, slots=True)
class SuddenCharge:
    """Sudden Charge: Stride twice, then optionally make a melee Strike.

    Reference: Pathfinder Player Core, p. 194 (Remaster).
    """

    weapon_id: str
    stride_feet: int = 25

    def __post_init__(self) -> None:
        require_id(self.weapon_id, "weapon ID")
        require_int(self.stride_feet, 5, 100, "stride distance")

    @property
    def actions(self) -> int:
        """Sudden Charge is a two-action activity."""
        return 2

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class DoubleSlice:
    """Double Slice: Strike with two weapons, add both damage rolls.

    Reference: Pathfinder Player Core, p. 194 (Remaster).
    """

    primary_weapon_id: str
    secondary_weapon_id: str

    def __post_init__(self) -> None:
        require_id(self.primary_weapon_id, "primary weapon ID")
        require_id(self.secondary_weapon_id, "secondary weapon ID")
        if self.primary_weapon_id == self.secondary_weapon_id:
            raise FighterFeatureError("weapons must be different")

    @property
    def actions(self) -> int:
        """Double Slice costs 2 actions."""
        return 2

    @property
    def requires_two_weapons(self) -> bool:
        return True

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class ReactiveStrike:
    """Reactive Strike: reaction Strike when a creature within reach uses an action.

    Reference: Pathfinder Player Core, p. 194 (Remaster).
    """

    weapon_id: str
    reach_feet: int = 5

    def __post_init__(self) -> None:
        require_id(self.weapon_id, "weapon ID")
        require_int(self.reach_feet, 5, 20, "reach")

    @property
    def actions(self) -> int:
        """Reactive Strike is a reaction (0 actions)."""
        return 0

    @property
    def is_reaction(self) -> bool:
        return True

    def can_trigger(self, *, trigger: str, distance_feet: int, reaction_available: bool) -> bool:
        """Evaluate the trigger at the relevant point in movement, with Step excluded."""
        require_int(distance_feet, 0, 1000, "trigger distance")
        return reaction_available and distance_feet <= self.reach_feet and trigger in (
            "manipulate", "move", "ranged_attack", "leaves_square_during_move",
        )

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class ShieldRaise:
    """Raise a Shield: gain +2 AC until next turn.

    Reference: Pathfinder Player Core, p. 195 (Remaster).
    """

    shield_id: str
    ac_bonus: int = 2

    def __post_init__(self) -> None:
        require_id(self.shield_id, "shield ID")
        require_int(self.ac_bonus, 1, 4, "AC bonus")

    @property
    def actions(self) -> int:
        """Raise Shield costs 1 action."""
        return 1

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class ShieldBlock:
    """Shield Block: reaction to reduce damage by shield hardness.

    Reference: Pathfinder Player Core, p. 195 (Remaster).
    """

    shield_id: str
    hardness: int

    def __post_init__(self) -> None:
        require_id(self.shield_id, "shield ID")
        require_int(self.hardness, 0, 20, "hardness")

    @property
    def actions(self) -> int:
        """Shield Block is a reaction (0 actions)."""
        return 0

    @property
    def is_reaction(self) -> bool:
        return True

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION

    def can_trigger(self, *, raised: bool, usable: bool, physical_attack: bool, reaction_available: bool) -> bool:
        return raised and usable and physical_attack and reaction_available

    def reduce_damage(self, incoming_damage: int) -> int:
        """Reduce damage by hardness (minimum 0)."""
        require_int(incoming_damage, 0, 10000, "incoming damage")
        return max(0, incoming_damage - self.hardness)


def double_slice_damage(
    primary_dice: int,
    primary_sides: int,
    secondary_dice: int,
    secondary_sides: int,
    precision_damage: int = 0,
) -> str:
    """Compute Double Slice damage expression.

    Double Slice combines both weapon damage rolls plus precision damage.
    """
    require_int(primary_dice, 1, 20, "primary dice")
    require_int(primary_sides, 2, 100, "primary sides")
    require_int(secondary_dice, 1, 20, "secondary dice")
    require_int(secondary_sides, 2, 100, "secondary sides")
    require_int(precision_damage, 0, 100, "precision damage")
    base = f"{primary_dice}d{primary_sides}+{secondary_dice}d{secondary_sides}"
    if precision_damage > 0:
        return f"{base}+{precision_damage}"
    return base