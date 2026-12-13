"""Bounded dice expression parser and OS-backed randomness engine.

Invariants:
- Expressions are parsed and validated before any random draw occurs.
- Invalid or out-of-bounds expressions raise DiceExpressionError and draw zero dice.
- Production randomness uses OS-backed ``secrets`` exclusively; caller-supplied
  seeds or die values are rejected.
- Deterministic sources are exercised through a private helper in tests.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

MAX_EXPRESSION_LENGTH = 1024
MAX_GROUPS = 20
MAX_DICE_PER_GROUP = 100
MAX_TOTAL_DICE = 200
MAX_DIE_SIDES = 1000
MAX_CONSTANT_ABS = 10_000

KeepDropMode = Literal["kh", "kl", "dh", "dl"]

_TERM_RE = re.compile(
    r"^\s*([+-])?\s*(?:([0-9]*)[dD]([0-9]+)(?:(kh|kl|dh|dl)([0-9]+))?|([0-9]+))\s*$"
)
_SPLIT_RE = re.compile(r"[+-]?[^+-]+")


class DiceExpressionError(ValueError):
    """Raised when a dice expression is malformed or exceeds safety bounds."""


class RandomnessSource(Protocol):
    """Protocol for drawing uniform integers in ``[1, sides]``."""

    generator_kind: str

    def draw_die(self, sides: int) -> int:
        """Return a single die roll in ``[1, sides]``."""


class ProductionRandomness:
    """OS-backed cryptographic randomness source for production rolls."""

    generator_kind: str = "os_secrets"

    def draw_die(self, sides: int) -> int:
        if type(sides) is not int or not 2 <= sides <= MAX_DIE_SIDES:
            raise DiceExpressionError(f"Die sides {sides} out of bounds [2, {MAX_DIE_SIDES}]")
        return secrets.randbelow(sides) + 1


@dataclass(frozen=True, slots=True)
class DiceGroup:
    """A single validated dice term such as ``2d20kh1`` or ``-1d6``."""

    sign: Literal[1, -1]
    count: int
    sides: int
    keep_drop_mode: KeepDropMode | None = None
    keep_drop_count: int | None = None

    def canonical(self) -> str:
        prefix = "-" if self.sign < 0 else ""
        base = f"{prefix}{self.count}d{self.sides}"
        if self.keep_drop_mode is not None and self.keep_drop_count is not None:
            return f"{base}{self.keep_drop_mode}{self.keep_drop_count}"
        return base


@dataclass(frozen=True, slots=True)
class ParsedDiceExpression:
    """Canonical, validated representation of a dice expression."""

    raw_expression: str
    canonical_expression: str
    groups: tuple[DiceGroup, ...]
    constant_modifier: int
    total_dice: int


@dataclass(frozen=True, slots=True)
class DiceGroupResult:
    """Auditable outcome of a single dice group."""

    canonical_group: str
    sign: Literal[1, -1]
    sides: int
    raw_draws: tuple[int, ...]
    kept_draws: tuple[int, ...]
    dropped_draws: tuple[int, ...]
    subtotal: int


@dataclass(frozen=True, slots=True)
class DiceRollReceipt:
    """Complete, auditable receipt for a dice expression roll."""

    expression: str
    canonical_expression: str
    generator_kind: str
    group_results: tuple[DiceGroupResult, ...]
    constant_modifier: int
    total: int


def parse_dice_expression(expression: str) -> ParsedDiceExpression:
    """Parse and validate a bounded dice expression before any RNG draw."""
    if not isinstance(expression, str):
        raise DiceExpressionError("Dice expression must be a string")
    if len(expression) > MAX_EXPRESSION_LENGTH:
        raise DiceExpressionError("Dice expression exceeds maximum length")
    stripped = expression.strip()
    if not stripped:
        raise DiceExpressionError("Dice expression cannot be empty")

    tokens = _SPLIT_RE.findall(stripped)
    if "".join(tokens) != stripped:
        raise DiceExpressionError("Malformed dice expression")

    groups: list[DiceGroup] = []
    constant_modifier = 0
    total_dice = 0

    for idx, token in enumerate(tokens):
        match = _TERM_RE.fullmatch(token)
        if match is None:
            raise DiceExpressionError("Invalid dice term")

        sign_str, count_str, sides_str, kd_mode, kd_count_str, const_str = match.groups()
        if idx > 0 and sign_str is None:
            raise DiceExpressionError(f"Missing operator before {token!r}")
        sign: Literal[1, -1] = -1 if sign_str == "-" else 1

        if const_str is not None:
            value = int(const_str)
            constant_modifier += sign * value
            if abs(constant_modifier) > MAX_CONSTANT_ABS:
                raise DiceExpressionError(
                    f"Constant modifier {constant_modifier} exceeds +/-{MAX_CONSTANT_ABS}"
                )
            continue

        count = int(count_str) if count_str else 1
        sides = int(sides_str)

        if count < 1 or count > MAX_DICE_PER_GROUP:
            raise DiceExpressionError(
                f"Dice count {count} out of bounds [1, {MAX_DICE_PER_GROUP}]"
            )
        if sides < 2 or sides > MAX_DIE_SIDES:
            raise DiceExpressionError(
                f"Die sides {sides} out of bounds [2, {MAX_DIE_SIDES}]"
            )

        total_dice += count
        if total_dice > MAX_TOTAL_DICE:
            raise DiceExpressionError(
                f"Total dice {total_dice} exceeds {MAX_TOTAL_DICE}"
            )

        parsed_kd_mode: KeepDropMode | None = None
        parsed_kd_count: int | None = None
        if kd_mode is not None:
            parsed_kd_mode = kd_mode  # type: ignore[assignment]
            parsed_kd_count = int(kd_count_str)
            if parsed_kd_count < 1 or parsed_kd_count > count:
                raise DiceExpressionError(
                    f"Keep/drop count {parsed_kd_count} out of bounds for {count} dice"
                )
            if parsed_kd_mode in ("dh", "dl") and parsed_kd_count >= count:
                raise DiceExpressionError(
                    f"Cannot drop {parsed_kd_count} of {count} dice; at least 1 must remain"
                )

        groups.append(
            DiceGroup(
                sign=sign,
                count=count,
                sides=sides,
                keep_drop_mode=parsed_kd_mode,
                keep_drop_count=parsed_kd_count,
            )
        )

    if not groups:
        raise DiceExpressionError("Dice expression must contain at least one die group")
    if len(groups) > MAX_GROUPS:
        raise DiceExpressionError(f"Too many dice groups ({len(groups)} > {MAX_GROUPS})")

    canonical_parts: list[str] = []
    for i, group in enumerate(groups):
        text = group.canonical()
        if i > 0 and group.sign > 0:
            canonical_parts.append(f"+{text}")
        else:
            canonical_parts.append(text)
    if constant_modifier > 0:
        canonical_parts.append(f"+{constant_modifier}")
    elif constant_modifier < 0:
        canonical_parts.append(str(constant_modifier))

    return ParsedDiceExpression(
        raw_expression=expression,
        canonical_expression="".join(canonical_parts),
        groups=tuple(groups),
        constant_modifier=constant_modifier,
        total_dice=total_dice,
    )


def _select_kept_and_dropped(
    raw_draws: Sequence[int],
    mode: KeepDropMode | None,
    count: int | None,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    if mode is None or count is None:
        return tuple(raw_draws), ()

    indexed = sorted(enumerate(raw_draws), key=lambda item: (item[1], item[0]))
    if mode == "kh":
        keep_indices = {idx for idx, _ in indexed[-count:]}
    elif mode == "kl":
        keep_indices = {idx for idx, _ in indexed[:count]}
    elif mode == "dh":
        keep_indices = {idx for idx, _ in indexed[:-count]}
    elif mode == "dl":
        keep_indices = {idx for idx, _ in indexed[count:]}
    else:
        raise DiceExpressionError(f"Unsupported keep/drop mode: {mode}")

    kept = tuple(val for idx, val in enumerate(raw_draws) if idx in keep_indices)
    dropped = tuple(val for idx, val in enumerate(raw_draws) if idx not in keep_indices)
    return kept, dropped


def roll_dice(expression: str) -> DiceRollReceipt:
    """Validate an expression and roll using only OS-backed randomness."""
    return _roll_dice(expression, ProductionRandomness())


def _roll_dice(expression: str, source: RandomnessSource) -> DiceRollReceipt:
    parsed = parse_dice_expression(expression)

    group_results: list[DiceGroupResult] = []
    total = parsed.constant_modifier

    for group in parsed.groups:
        raw_draws = tuple(source.draw_die(group.sides) for _ in range(group.count))
        kept, dropped = _select_kept_and_dropped(
            raw_draws, group.keep_drop_mode, group.keep_drop_count
        )
        subtotal = group.sign * sum(kept)
        total += subtotal
        group_results.append(
            DiceGroupResult(
                canonical_group=group.canonical(),
                sign=group.sign,
                sides=group.sides,
                raw_draws=raw_draws,
                kept_draws=kept,
                dropped_draws=dropped,
                subtotal=subtotal,
            )
        )

    return DiceRollReceipt(
        expression=parsed.raw_expression,
        canonical_expression=parsed.canonical_expression,
        generator_kind=source.generator_kind,
        group_results=tuple(group_results),
        constant_modifier=parsed.constant_modifier,
        total=total,
    )
