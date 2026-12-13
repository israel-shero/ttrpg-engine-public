"""Authoritative dice expression parsing and OS-backed randomness."""

from ttrpg_engine.randomness.dice import (
    DiceExpressionError,
    DiceGroup,
    DiceGroupResult,
    DiceRollReceipt,
    ParsedDiceExpression,
    ProductionRandomness,
    RandomnessSource,
    parse_dice_expression,
    roll_dice,
)

__all__ = [
    "DiceExpressionError",
    "DiceGroup",
    "DiceGroupResult",
    "DiceRollReceipt",
    "ParsedDiceExpression",
    "ProductionRandomness",
    "RandomnessSource",
    "parse_dice_expression",
    "roll_dice",
]
