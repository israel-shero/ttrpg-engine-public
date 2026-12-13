from __future__ import annotations

import unittest
from collections.abc import Sequence
from unittest.mock import patch

from ttrpg_engine.randomness import (
    DiceExpressionError,
    parse_dice_expression,
    roll_dice,
)
from ttrpg_engine.randomness.dice import (
    MAX_CONSTANT_ABS,
    MAX_DICE_PER_GROUP,
    MAX_DIE_SIDES,
    MAX_EXPRESSION_LENGTH,
    MAX_GROUPS,
    MAX_TOTAL_DICE,
    _roll_dice,
)


class DeterministicTestRandomness:
    generator_kind = "deterministic_test"

    def __init__(self, draws: Sequence[int]) -> None:
        self.draws = iter(draws)

    def draw_die(self, sides: int) -> int:
        draw = next(self.draws)
        if not 1 <= draw <= sides:
            raise AssertionError(f"test draw outside d{sides}")
        return draw


class SpyRandomness:
    generator_kind = "spy"

    def __init__(self) -> None:
        self.calls: list[int] = []

    def draw_die(self, sides: int) -> int:
        self.calls.append(sides)
        return 1


class DiceTests(unittest.TestCase):
    def test_parse_canonical_and_signed_constants(self) -> None:
        parsed = parse_dice_expression("  2d6 + 1d4 - 1d8 + 5 - 2 ")
        self.assertEqual(parsed.canonical_expression, "2d6+1d4-1d8+3")
        self.assertEqual(parsed.constant_modifier, 3)
        self.assertEqual(parsed.total_dice, 4)
        self.assertEqual(len(parsed.groups), 3)

    def test_keep_and_drop_modes(self) -> None:
        receipt_kh = _roll_dice("4d6kh3", DeterministicTestRandomness([2, 6, 1, 5]))
        self.assertEqual(receipt_kh.group_results[0].raw_draws, (2, 6, 1, 5))
        self.assertEqual(receipt_kh.group_results[0].kept_draws, (2, 6, 5))
        self.assertEqual(receipt_kh.group_results[0].dropped_draws, (1,))
        self.assertEqual(receipt_kh.total, 13)
        self.assertEqual(receipt_kh.generator_kind, "deterministic_test")

        receipt_kl = _roll_dice("2d20kl1+4", DeterministicTestRandomness([17, 4]))
        self.assertEqual(receipt_kl.group_results[0].kept_draws, (4,))
        self.assertEqual(receipt_kl.group_results[0].dropped_draws, (17,))
        self.assertEqual(receipt_kl.total, 8)

        receipt_dh = _roll_dice("3d8dh1", DeterministicTestRandomness([3, 8, 5]))
        self.assertEqual(receipt_dh.group_results[0].kept_draws, (3, 5))
        self.assertEqual(receipt_dh.group_results[0].dropped_draws, (8,))
        self.assertEqual(receipt_dh.total, 8)

        receipt_dl = _roll_dice("3d8dl1", DeterministicTestRandomness([3, 8, 5]))
        self.assertEqual(receipt_dl.group_results[0].kept_draws, (8, 5))
        self.assertEqual(receipt_dl.group_results[0].dropped_draws, (3,))
        self.assertEqual(receipt_dl.total, 13)

    def test_invalid_expressions_draw_zero_dice(self) -> None:
        bad_expressions = [
            "",
            "   ",
            "+",
            "-",
            "5",
            "0d6",
            "1d1",
            "1d0",
            f"{MAX_DICE_PER_GROUP + 1}d6",
            f"1d{MAX_DIE_SIDES + 1}",
            f"1d6+{MAX_CONSTANT_ABS + 1}",
            "2d6kh3",
            "2d6kh0",
            "2d6dl2",
            "2d6dh2",
            "2d6+foo",
            "2d6 1d4",
            "1 2d6",
            "1d 6",
            "1d6+1 2",
            "2d6 kh1",
            "1d6++1",
            "1d6-",
            "１d6",
            "1d" + "9" * MAX_EXPRESSION_LENGTH,
            "+".join(["1d6"] * (MAX_GROUPS + 1)),
            f"{MAX_DICE_PER_GROUP}d6+{MAX_DICE_PER_GROUP}d6+1d6",
        ]
        assert MAX_TOTAL_DICE == 200
        for expr in bad_expressions:
            spy = SpyRandomness()
            with self.subTest(expr=expr):
                with self.assertRaises(DiceExpressionError):
                    _roll_dice(expr, spy)
                self.assertEqual(spy.calls, [])

    def test_production_randomness_bounds_and_metadata(self) -> None:
        with patch("ttrpg_engine.randomness.dice.secrets.randbelow", side_effect=[0, 19, 7]) as draw:
            receipt = roll_dice("3d20+2")
            self.assertEqual([call.args for call in draw.call_args_list], [(20,), (20,), (20,)])
            with self.assertRaises(TypeError):
                roll_dice("1d20", rng=SpyRandomness())
            self.assertEqual(draw.call_count, 3)
        self.assertEqual(receipt.generator_kind, "os_secrets")
        self.assertEqual(receipt.group_results[0].raw_draws, (1, 20, 8))
        self.assertEqual(receipt.total, 31)

    def test_inclusive_bounds(self) -> None:
        self.assertEqual(parse_dice_expression("d2").canonical_expression, "1d2")
        largest = f"{MAX_DICE_PER_GROUP}d{MAX_DIE_SIDES}"
        expression = f"{largest}+{largest}+{MAX_CONSTANT_ABS}"
        self.assertEqual(parse_dice_expression(expression).total_dice, MAX_TOTAL_DICE)
        self.assertEqual(len(parse_dice_expression("+".join(["d2"] * MAX_GROUPS)).groups),
                         MAX_GROUPS)
        self.assertEqual(parse_dice_expression(f"d2-{MAX_CONSTANT_ABS}").constant_modifier,
                         -MAX_CONSTANT_ABS)
        at_length = "d2" + " " * (MAX_EXPRESSION_LENGTH - 2)
        self.assertEqual(parse_dice_expression(at_length).canonical_expression, "1d2")
