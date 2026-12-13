"""PF2e Remaster Druid class features.

Implements Druid orders and familiar mechanics.
Mechanics reference Pathfinder Player Core (first printing, Fall 2024 errata).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ttrpg_engine.contracts import IDENTIFIER
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION


class DruidFeatureError(ValueError):
    """Invalid or unsupported Druid feature."""


class DruidFeature(StrEnum):
    """Druid class features."""

    ORDER = "order"
    FAMILIAR = "familiar"


class OrderType(StrEnum):
    """Druid order types."""

    ANIMAL = "animal"
    LEAF = "leaf"
    LAND = "land"
    STORM = "storm"
    WILD = "wild"


def require_id(value: object, field: str) -> None:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise DruidFeatureError(f"invalid {field}")


def require_int(value: object, minimum: int, maximum: int, field: str) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise DruidFeatureError(f"invalid {field}")


@dataclass(frozen=True, slots=True)
class DruidOrder:
    """Druid order membership.

    Reference: Pathfinder Player Core, p. 203 (Remaster).
    """

    order: OrderType
    level: int

    def __post_init__(self) -> None:
        if not isinstance(self.order, OrderType):
            raise DruidFeatureError("invalid order")
        require_int(self.level, 1, 20, "level")

    @property
    def trained_skill(self) -> str:
        """Skill trained by order."""
        return {
            OrderType.ANIMAL: "Athletics",
            OrderType.LEAF: "Diplomacy",
            OrderType.LAND: "Survival",
            OrderType.STORM: "Acrobatics",
            OrderType.WILD: "Intimidation",
        }[self.order]

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class Familiar:
    """Druid familiar.

    Reference: Pathfinder Player Core, p. 204 (Remaster).
    """

    familiar_id: str
    name: str
    level: int
    abilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_id(self.familiar_id, "familiar ID")
        if not isinstance(self.name, str) or not self.name.strip():
            raise DruidFeatureError("familiar name is required")
        require_int(self.level, 1, 20, "level")
        if any(not isinstance(ability, str) or not ability.strip() for ability in self.abilities):
            raise DruidFeatureError("invalid familiar ability")

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION

    def can_use_ability(self, ability: str) -> bool:
        """Check if familiar has a specific ability."""
        return ability in self.abilities

@dataclass(frozen=True, slots=True)
class HealLivingTarget:
    """Single-target Heal (Player Core). Area and undead effects need other handlers."""

    rank: int
    actions: int

    def __post_init__(self) -> None:
        require_int(self.rank, 1, 10, "Heal rank")
        require_int(self.actions, 1, 2, "supported Heal action cost")

    @property
    def healing_expression(self) -> str:
        return f"{self.rank}d8+{8 * self.rank}" if self.actions == 2 else f"{self.rank}d8"

    def validate_use(
        self, *, distance_feet: int, touch_reachable: bool, living: bool, actions_remaining: int,
    ) -> None:
        require_int(distance_feet, 0, 1000, "target distance")
        require_int(actions_remaining, 0, 3, "remaining actions")
        in_range = touch_reachable if self.actions == 1 else distance_feet <= 30
        if not living or not in_range or actions_remaining < self.actions:
            raise DruidFeatureError("Heal unavailable for the living target")
