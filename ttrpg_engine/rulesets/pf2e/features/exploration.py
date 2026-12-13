"""PF2e Remaster exploration actions.

Implements Survival Track, Athletics Shove, Demoralize, Stealth, and Medicine.
Mechanics reference Pathfinder Player Core (first printing, Fall 2024 errata).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ttrpg_engine.contracts import IDENTIFIER
from ttrpg_engine.rulesets.pf2e.checks import (
    PF2E_REMASTER_RULES_VERSION,
)


class ExplorationError(ValueError):
    """Invalid or unsupported exploration action."""


class ExplorationAction(StrEnum):
    """Exploration action types."""

    SURVIVAL = "survival"
    ATHLETICS_SHOVE = "athletics_shove"
    DEMORALIZE = "demoralize"
    STEALTH = "stealth"
    MEDICINE = "medicine"


def require_id(value: object, field: str) -> None:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise ExplorationError(f"invalid {field}")


def require_int(value: object, minimum: int, maximum: int, field: str) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ExplorationError(f"invalid {field}")


@dataclass(frozen=True, slots=True)
class SurvivalTrack:
    """Survival Track exploration activity.

    Reference: Pathfinder Player Core, p. 229 (Remaster).
    """

    proficiency_bonus: int
    dc: int

    def __post_init__(self) -> None:
        require_int(self.proficiency_bonus, -100, 100, "proficiency bonus")
        require_int(self.dc, 0, 100, "DC")

    @property
    def actions(self) -> int:
        """Survival Track is an exploration activity (no action cost in encounter)."""
        return 0

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class AthleticsShove:
    """Athletics Shove: push a creature back.

    Reference: Pathfinder Player Core, p. 226 (Remaster).
    """

    attack_bonus: int
    dc: int

    def __post_init__(self) -> None:
        require_int(self.attack_bonus, -100, 100, "attack bonus")
        require_int(self.dc, 0, 100, "DC")

    @property
    def actions(self) -> int:
        """Shove costs 1 action."""
        return 1

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION

    def shove_distance(self, degree: str) -> int:
        """Distance pushed based on degree of success."""
        return {
            "critical_failure": 0,
            "failure": 0,
            "success": 5,
            "critical_success": 10,
        }.get(degree, 0)


@dataclass(frozen=True, slots=True)
class Demoralize:
    """Demoralize: frighten a creature.

    Reference: Pathfinder Player Core, p. 227 (Remaster).
    """

    intimidation_bonus: int
    will_dc: int
    level: int

    def __post_init__(self) -> None:
        require_int(self.intimidation_bonus, -100, 100, "intimidation bonus")
        require_int(self.will_dc, 0, 100, "will DC")
        require_int(self.level, 1, 20, "level")

    @property
    def actions(self) -> int:
        """Demoralize costs 1 action."""
        return 1

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION

    def frightened_value(self, degree: str) -> int:
        """Frightened condition value based on degree."""
        return {
            "critical_failure": 0,
            "failure": 0,
            "success": 1,
            "critical_success": 2,
        }.get(degree, 0)


@dataclass(frozen=True, slots=True)
class StealthAction:
    """Stealth exploration and encounter action.

    Reference: Pathfinder Player Core, p. 232 (Remaster).
    """

    stealth_bonus: int
    perception_dc: int

    def __post_init__(self) -> None:
        require_int(self.stealth_bonus, -100, 100, "stealth bonus")
        require_int(self.perception_dc, 0, 100, "perception DC")

    @property
    def actions(self) -> int:
        """Stealth as an exploration activity costs 0 actions."""
        return 0

    @property
    def encounter_actions(self) -> int:
        """Hide in encounter mode costs 1 action."""
        return 1

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION


@dataclass(frozen=True, slots=True)
class MedicineAction:
    """Medicine exploration and encounter action.

    Reference: Pathfinder Player Core, p. 228 (Remaster).
    """

    medicine_bonus: int
    dc: int
    healing_amount: int = 0

    def __post_init__(self) -> None:
        require_int(self.medicine_bonus, -100, 100, "medicine bonus")
        require_int(self.dc, 0, 100, "DC")
        require_int(self.healing_amount, 0, 1000, "healing amount")

    @property
    def actions(self) -> int:
        """Treat Wounds as an exploration activity costs 0 actions."""
        return 0

    @property
    def encounter_actions(self) -> int:
        """Battle Medicine in encounter mode costs 1 action."""
        return 1

    @property
    def rules_version(self) -> str:
        return PF2E_REMASTER_RULES_VERSION

    def healing_for_degree(self, degree: str) -> int:
        """Healing based on degree of success."""
        return {
            "critical_failure": 0,
            "failure": 0,
            "success": self.healing_amount,
            "critical_success": self.healing_amount * 2,
        }.get(degree, 0)