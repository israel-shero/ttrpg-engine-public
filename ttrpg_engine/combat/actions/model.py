"""Trusted input profiles and deterministic PF2e combat mechanics."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from ttrpg_engine.contracts import IDENTIFIER, ContractError, ErrorCode
from ttrpg_engine.inventory import Durability
from ttrpg_engine.maps import FEET_PER_SQUARE, Cell, GridError, GridMap, MovementCost
from ttrpg_engine.randomness import parse_dice_expression

RULES_SOURCE = "Paizo Pathfinder Player Core, pp. 262, 274, 284, 416–419, 445–453 (Remaster)"
PHYSICAL = frozenset({"bludgeoning", "piercing", "slashing"})


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(ErrorCode.ACTION_CONFLICT, message)


class DamageTrigger(StrEnum):
    HIT = "hit"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class DamageComponent:
    damage_type: str
    expression: str
    trigger: DamageTrigger = DamageTrigger.HIT
    condition: str | None = None

    def __post_init__(self) -> None:
        require(bool(IDENTIFIER.fullmatch(self.damage_type)) and self.damage_type != "all"
                and isinstance(self.trigger, DamageTrigger)
                and (self.condition is None or bool(IDENTIFIER.fullmatch(self.condition))),
                "invalid damage component")
        parse_dice_expression(self.expression)


@dataclass(frozen=True, slots=True)
class Weapon:
    """Approved, wielded melee Strike profile."""

    attack_modifier: int
    damage: tuple[DamageComponent, ...]
    reach: int = 5
    agile: bool = False
    critical_effect: str | None = None

    def __post_init__(self) -> None:
        require(type(self.attack_modifier) is int and -100 <= self.attack_modifier <= 100
                and type(self.reach) is int and self.reach >= FEET_PER_SQUARE
                and type(self.agile) is bool and 1 <= len(self.damage) <= 8
                and self.damage[0].trigger is DamageTrigger.HIT
                and self.damage[0].condition is None
                and (self.critical_effect is None
                     or bool(IDENTIFIER.fullmatch(self.critical_effect))),
                "invalid weapon profile")






@dataclass(frozen=True, slots=True)
class Defense:
    ac: int
    immunities: frozenset[str] = frozenset()
    weaknesses: Mapping[str, int] = field(default_factory=dict)
    resistances: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require(type(self.ac) is int and 0 <= self.ac <= 196, "invalid armor class")
        require(all(bool(IDENTIFIER.fullmatch(key)) for key in self.immunities),
                "invalid damage immunity")
        object.__setattr__(self, "immunities", frozenset(self.immunities))
        for name in ("weaknesses", "resistances"):
            values = getattr(self, name)
            require(all(bool(IDENTIFIER.fullmatch(key)) and type(value) is int
                        and 0 < value <= 10_000 for key, value in values.items()),
                    "invalid damage defense")
            object.__setattr__(self, name, MappingProxyType(dict(values)))


@dataclass(frozen=True, slots=True)
class Fighter:
    hp: int
    defense: Defense
    speed: int = 25
    weapons: Mapping[str, Weapon] = field(default_factory=dict)
    conditions: frozenset[str] = frozenset()
    shield: Durability | None = None
    shield_raised: bool = False
    shield_block: bool = False
    shield_ac_bonus: int = 2
    reactive_shield: bool = False

    def __post_init__(self) -> None:
        require(type(self.hp) is int and self.hp >= 0
                and type(self.speed) is int and self.speed >= 0
                and type(self.shield_raised) is bool and type(self.shield_block) is bool
                and type(self.reactive_shield) is bool
                and type(self.shield_ac_bonus) is int and 0 <= self.shield_ac_bonus <= 4
                and all(bool(IDENTIFIER.fullmatch(key)) for key in self.weapons),
                "invalid combatant profile")
        object.__setattr__(self, "weapons", MappingProxyType(dict(self.weapons)))
        object.__setattr__(self, "conditions", frozenset(self.conditions))

    @property
    def usable_raised_shield(self) -> bool:
        return bool(self.shield_raised and self.shield is not None
                    and not self.shield.broken and not self.shield.destroyed)


def multiple_attack_penalty(previous_attacks: int, agile: bool) -> int:
    require(type(previous_attacks) is int and previous_attacks >= 0, "invalid attack count")
    return -min(previous_attacks, 2) * (4 if agile else 5)


def movement_cost(
    grid: GridMap, actor_id: str, fighter: Fighter, path: tuple[Cell, ...], *,
    step: bool, diagonals_used: int,
) -> MovementCost:
    require(len(path) >= 2 and path[0] != path[-1], "movement requires a new destination")
    try:
        if step:
            require(fighter.speed >= 10 and len(path) == 2 and not grid.tile(path[1]).extra_feet,
                    "Step requires Speed 10 and one clear square")
        cost = grid.movement_cost(actor_id, path, diagonals_used=0 if step else diagonals_used)
    except GridError as error:
        raise ContractError(ErrorCode.ACTION_CONFLICT, "illegal movement path") from error
    require(step or cost.feet <= fighter.speed, "movement exceeds Speed")
    if step:
        return MovementCost(cost.feet, diagonals_used)
    return cost


def mitigate_damage(
    components: tuple[tuple[str, int], ...], defense: Defense,
) -> dict[str, int]:
    """Apply immunities, weaknesses and resistances to a single Strike by damage type."""
    totals: dict[str, int] = defaultdict(int)
    if "all" in defense.immunities:
        return {}
    for damage_type, amount in components:
        if amount > 0 and damage_type not in defense.immunities:
            totals[damage_type] += amount
    adjusted = {
        damage_type: amount + defense.weaknesses.get(damage_type, 0)
        for damage_type, amount in totals.items()
    }
    if not adjusted:
        return adjusted

    # General weakness triggers once. The canonical first eligible type carries it.
    first_type = min(adjusted)
    adjusted[first_type] += defense.weaknesses.get("all", 0)
    typed = {
        damage_type: max(0, amount - defense.resistances.get(damage_type, 0))
        for damage_type, amount in adjusted.items()
    }
    # A single damage type uses its better resistance. Allocate resistance to all
    # to the eligible type where it gives the greatest additional reduction.
    general = defense.resistances.get("all", 0)
    best_type = max(sorted(adjusted), key=lambda kind: (
        typed[kind] - max(0, adjusted[kind] - general)
    ))
    typed[best_type] = min(typed[best_type], max(0, adjusted[best_type] - general))
    return typed
