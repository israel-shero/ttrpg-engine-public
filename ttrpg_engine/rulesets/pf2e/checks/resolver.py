"""PF2e Remaster check resolution, typed modifier stacking, and fortune/misfortune.

Rules provenance:
- System: Pathfinder 2e Remaster (Player Core)
- Degree of Success: total >= DC + 10 -> Critical Success; total >= DC -> Success;
  total <= DC - 10 -> Critical Failure; otherwise Failure.
- Natural 20 shifts degree one step better; Natural 1 shifts degree one step worse.
- Typed stacking: highest bonus per type (status, circumstance, item) and worst
  (most negative) penalty per type; untyped bonuses and penalties stack.
- Fortune & Misfortune: a check cannot benefit from both; if both apply, they
  cancel out to a normal single d20 roll.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ttrpg_engine.randomness import roll_dice

PF2E_REMASTER_RULES_VERSION = "pf2e-remaster-1.0"
PF2E_REMASTER_RULES_SOURCE = "Paizo Pathfinder Player Core (Remaster), pp. 400–401"

ModifierType = Literal["status", "circumstance", "item", "untyped"]
ModifierKind = Literal["bonus", "penalty"]
FortuneMode = Literal["normal", "fortune", "misfortune"]
DegreeOfSuccess = Literal[
    "critical_failure",
    "failure",
    "success",
    "critical_success",
]

_DEGREE_ORDER: tuple[DegreeOfSuccess, ...] = (
    "critical_failure",
    "failure",
    "success",
    "critical_success",
)


class PF2eCheckError(ValueError):
    """Raised when check parameters or modifiers are invalid."""


@dataclass(frozen=True, slots=True)
class Modifier:
    """A single typed bonus or penalty contributing to a PF2e check."""

    label: str
    value: int
    modifier_type: ModifierType
    kind: ModifierKind

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label.strip():
            raise PF2eCheckError("Modifier label must be a nonempty string")
        if type(self.value) is not int:
            raise PF2eCheckError("Modifier value must be an integer")
        if self.modifier_type not in ("status", "circumstance", "item", "untyped"):
            raise PF2eCheckError("Unsupported modifier type")
        if self.kind not in ("bonus", "penalty"):
            raise PF2eCheckError("Unsupported modifier kind")
        if self.kind == "bonus" and self.value < 0:
            raise PF2eCheckError("Bonus modifier value must be non-negative")
        if self.kind == "penalty" and self.value > 0:
            raise PF2eCheckError("Penalty modifier value must be non-positive")


@dataclass(frozen=True, slots=True)
class ModifierBreakdown:
    """Resolved modifier total and the active/suppressed modifiers."""

    base_modifier: int
    active_modifiers: tuple[Modifier, ...]
    suppressed_modifiers: tuple[Modifier, ...]
    total_modifier: int


@dataclass(frozen=True, slots=True)
class PF2eCheckReceipt:
    """Auditable outcome of a PF2e check."""

    rules_version: str
    rules_source: str
    dc: int
    fortune_mode: FortuneMode
    raw_draws: tuple[int, ...]
    selected_die: int
    breakdown: ModifierBreakdown
    total: int
    base_degree: DegreeOfSuccess
    final_degree: DegreeOfSuccess
    natural_adjustment: int
    generator_kind: str


def resolve_typed_modifiers(
    base_modifier: int,
    modifiers: Sequence[Modifier],
) -> ModifierBreakdown:
    """Apply PF2e typed bonus/penalty stacking rules."""
    if type(base_modifier) is not int:
        raise PF2eCheckError("Base modifier must be an integer")
    if not isinstance(modifiers, Sequence):
        raise PF2eCheckError("Modifiers must be a sequence")

    best_bonuses: dict[str, Modifier] = {}
    worst_penalties: dict[str, Modifier] = {}
    active: list[Modifier] = []
    suppressed: list[Modifier] = []

    for mod in modifiers:
        if not isinstance(mod, Modifier):
            raise PF2eCheckError("Expected a typed modifier")
        if mod.value == 0:
            suppressed.append(mod)
            continue
        if mod.modifier_type == "untyped":
            active.append(mod)
            continue

        if mod.kind == "bonus":
            current = best_bonuses.get(mod.modifier_type)
            if current is None or mod.value > current.value:
                if current is not None:
                    suppressed.append(current)
                best_bonuses[mod.modifier_type] = mod
            else:
                suppressed.append(mod)
        else:
            current = worst_penalties.get(mod.modifier_type)
            if current is None or mod.value < current.value:
                if current is not None:
                    suppressed.append(current)
                worst_penalties[mod.modifier_type] = mod
            else:
                suppressed.append(mod)

    active.extend(best_bonuses.values())
    active.extend(worst_penalties.values())
    total_modifier = base_modifier + sum(m.value for m in active)
    return ModifierBreakdown(
        base_modifier=base_modifier,
        active_modifiers=tuple(active),
        suppressed_modifiers=tuple(suppressed),
        total_modifier=total_modifier,
    )


def _base_degree_of_success(total: int, dc: int) -> DegreeOfSuccess:
    if total >= dc + 10:
        return "critical_success"
    if total >= dc:
        return "success"
    if total <= dc - 10:
        return "critical_failure"
    return "failure"


def _apply_natural_adjustment(
    base_degree: DegreeOfSuccess,
    natural_die: int,
) -> tuple[DegreeOfSuccess, int]:
    idx = _DEGREE_ORDER.index(base_degree)
    if natural_die == 20:
        new_idx = min(len(_DEGREE_ORDER) - 1, idx + 1)
        return _DEGREE_ORDER[new_idx], new_idx - idx
    if natural_die == 1:
        new_idx = max(0, idx - 1)
        return _DEGREE_ORDER[new_idx], new_idx - idx
    return base_degree, 0


def retarget_pf2e_check(receipt: PF2eCheckReceipt, *, dc: int) -> PF2eCheckReceipt:
    """Apply a changed DC to the same rolled check, retaining all dice evidence."""
    if type(dc) is not int or not 0 <= dc <= 200:
        raise PF2eCheckError("DC must be an integer in [0, 200]")
    base_degree = _base_degree_of_success(receipt.total, dc)
    degree, adjustment = _apply_natural_adjustment(base_degree, receipt.selected_die)
    return replace(receipt, dc=dc, base_degree=base_degree, final_degree=degree,
                   natural_adjustment=adjustment)


def resolve_pf2e_check(
    *,
    dc: int,
    base_modifier: int = 0,
    modifiers: Sequence[Modifier] = (),
    fortune_count: int = 0,
    misfortune_count: int = 0,
) -> PF2eCheckReceipt:
    """Resolve a check with at most one selected roll-twice effect of each kind."""
    if type(dc) is not int or not 0 <= dc <= 200:
        raise PF2eCheckError("DC must be an integer in [0, 200]")
    if any(type(count) is not int or count not in (0, 1)
           for count in (fortune_count, misfortune_count)):
        raise PF2eCheckError("Select at most one supported effect of each kind")

    breakdown = resolve_typed_modifiers(base_modifier, modifiers)

    has_fortune = fortune_count > 0
    has_misfortune = misfortune_count > 0
    if has_fortune and not has_misfortune:
        fortune_mode: FortuneMode = "fortune"
        expr = "2d20kh1"
    elif has_misfortune and not has_fortune:
        fortune_mode = "misfortune"
        expr = "2d20kl1"
    else:
        fortune_mode = "normal"
        expr = "1d20"

    dice_receipt = roll_dice(expr)
    raw_draws = dice_receipt.group_results[0].raw_draws
    selected_die = dice_receipt.group_results[0].kept_draws[0]
    total = selected_die + breakdown.total_modifier

    base_degree = _base_degree_of_success(total, dc)
    final_degree, natural_adjustment = _apply_natural_adjustment(
        base_degree, selected_die
    )

    return PF2eCheckReceipt(
        rules_version=PF2E_REMASTER_RULES_VERSION,
        rules_source=PF2E_REMASTER_RULES_SOURCE,
        dc=dc,
        fortune_mode=fortune_mode,
        raw_draws=raw_draws,
        selected_die=selected_die,
        breakdown=breakdown,
        total=total,
        base_degree=base_degree,
        final_degree=final_degree,
        natural_adjustment=natural_adjustment,
        generator_kind=dice_receipt.generator_kind,
    )
