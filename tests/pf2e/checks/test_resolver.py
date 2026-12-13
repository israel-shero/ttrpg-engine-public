from __future__ import annotations

import unittest
from unittest.mock import patch

from ttrpg_engine.rulesets.pf2e.checks import (
    PF2E_REMASTER_RULES_SOURCE,
    PF2E_REMASTER_RULES_VERSION,
    Modifier,
    PF2eCheckError,
    resolve_pf2e_check,
    resolve_typed_modifiers,
)


def resolve_with_draws(*, draws, **kwargs):
    with patch("ttrpg_engine.randomness.dice.secrets.randbelow",
               side_effect=[die - 1 for die in draws]) as rng:
        receipt = resolve_pf2e_check(**kwargs)
    if [call.args for call in rng.call_args_list] != [(20,)] * len(draws):
        raise AssertionError("unexpected RNG calls")
    return receipt


class PF2eCheckTests(unittest.TestCase):
    def test_degree_boundary_matrix(self) -> None:
        # DC 20 with base_modifier 5, using non-1/non-20 rolls
        cases = [
            (5, "critical_failure"),   # total 10 == DC - 10
            (6, "failure"),            # total 11 == DC - 9
            (14, "failure"),           # total 19 == DC - 1
            (15, "success"),           # total 20 == DC
            (19, "success"),           # total 24 == DC + 4
        ]
        for die, expected in cases:
            with self.subTest(die=die):
                receipt = resolve_with_draws(
                    dc=20,
                    base_modifier=5,
                    draws=[die],
                )
                self.assertEqual(receipt.final_degree, expected)
                self.assertEqual(receipt.natural_adjustment, 0)

        # DC 10 with base_modifier 10, die 10 -> total 20 == DC + 10 -> critical_success
        crit_receipt = resolve_with_draws(
            dc=10,
            base_modifier=10,
            draws=[10],
        )
        self.assertEqual(crit_receipt.final_degree, "critical_success")

    def test_natural_20_and_natural_1_adjustments(self) -> None:
        # Nat 20 on an otherwise failure (20 + 0 = 20 vs DC 25 -> failure -> success)
        nat20_fail = resolve_with_draws(
            dc=25, base_modifier=0, draws=[20]
        )
        self.assertEqual(nat20_fail.base_degree, "failure")
        self.assertEqual(nat20_fail.final_degree, "success")
        self.assertEqual(nat20_fail.natural_adjustment, 1)

        # Nat 1 on an otherwise critical_success (1 + 30 = 31 vs DC 15 -> crit_success -> success)
        nat1_crit = resolve_with_draws(
            dc=15, base_modifier=30, draws=[1]
        )
        self.assertEqual(nat1_crit.base_degree, "critical_success")
        self.assertEqual(nat1_crit.final_degree, "success")
        self.assertEqual(nat1_crit.natural_adjustment, -1)

    def test_natural_adjustment_stops_at_degree_limits(self) -> None:
        for die, dc, expected in (
            (20, 10, "critical_success"),
            (1, 11, "critical_failure"),
        ):
            with self.subTest(die=die):
                result = resolve_with_draws(dc=dc, draws=[die])
                self.assertEqual(result.base_degree, expected)
                self.assertEqual(result.final_degree, expected)
                self.assertEqual(result.natural_adjustment, 0)

    def test_typed_modifier_stacking(self) -> None:
        mods = [
            Modifier("Inspire Courage", 1, "status", "bonus"),
            Modifier("Heroism", 2, "status", "bonus"),
            Modifier("Flanking", 2, "circumstance", "bonus"),
            Modifier("Frightened 1", -1, "status", "penalty"),
            Modifier("Sickened 2", -2, "status", "penalty"),
            Modifier("MAP", -5, "untyped", "penalty"),
            Modifier("Extra", -1, "untyped", "penalty"),
        ]
        breakdown = resolve_typed_modifiers(10, mods)
        # +2 status, +2 circumstance, -2 status, -5 untyped, -1 untyped = -4 => 10 - 4 = 6
        self.assertEqual(breakdown.total_modifier, 6)
        self.assertEqual(len(breakdown.suppressed_modifiers), 2)

    def test_equal_and_zero_modifiers_are_suppressed(self) -> None:
        modifiers = [
            Modifier("first bonus", 2, "item", "bonus"),
            Modifier("tied bonus", 2, "item", "bonus"),
            Modifier("first penalty", -3, "item", "penalty"),
            Modifier("weaker penalty", -1, "item", "penalty"),
            Modifier("zero", 0, "untyped", "penalty"),
        ]
        breakdown = resolve_typed_modifiers(10, modifiers)
        self.assertEqual(breakdown.active_modifiers, (modifiers[0], modifiers[2]))
        self.assertEqual(breakdown.suppressed_modifiers,
                         (modifiers[1], modifiers[3], modifiers[4]))
        self.assertEqual(breakdown.total_modifier, 9)

    def test_fortune_and_misfortune_interactions(self) -> None:
        fortune = resolve_with_draws(
            dc=15,
            base_modifier=0,
            fortune_count=1,
            draws=[4, 18],
        )
        self.assertEqual(fortune.fortune_mode, "fortune")
        self.assertEqual(fortune.raw_draws, (4, 18))
        self.assertEqual(fortune.selected_die, 18)

        misfortune = resolve_with_draws(
            dc=15,
            base_modifier=0,
            misfortune_count=1,
            draws=[18, 4],
        )
        self.assertEqual(misfortune.fortune_mode, "misfortune")
        self.assertEqual(misfortune.selected_die, 4)

        cancelled = resolve_with_draws(
            dc=15,
            base_modifier=0,
            fortune_count=1,
            misfortune_count=1,
            draws=[12],
        )
        self.assertEqual(cancelled.fortune_mode, "normal")
        self.assertEqual(cancelled.raw_draws, (12,))
        self.assertEqual(cancelled.selected_die, 12)

    def test_provenance_and_invalid_inputs(self) -> None:
        receipt = resolve_with_draws(
            dc=15, base_modifier=3, draws=[12]
        )
        self.assertEqual(receipt.rules_version, PF2E_REMASTER_RULES_VERSION)
        self.assertEqual(receipt.rules_source, PF2E_REMASTER_RULES_SOURCE)

        self.assertEqual(receipt.generator_kind, "os_secrets")

        with patch("ttrpg_engine.randomness.dice.secrets.randbelow") as rng:
            for invalid in (
                {"dc": -1}, {"dc": 201}, {"dc": True}, {"dc": 15.0},
                {"base_modifier": False}, {"modifiers": [object()]}, {"modifiers": None},
                {"fortune_count": -1}, {"fortune_count": 2}, {"misfortune_count": True},
                {"misfortune_count": 1.5},
            ):
                with self.subTest(invalid=invalid), self.assertRaises(PF2eCheckError):
                    resolve_pf2e_check(**({"dc": 15} | invalid))
            with self.assertRaises(TypeError):
                resolve_pf2e_check(dc=15, rng=object())
            rng.assert_not_called()

    def test_invalid_modifiers(self) -> None:
        for fields in (
            (" ", 1, "status", "bonus"), ("bad", True, "status", "bonus"),
            ("bad", 1, "unknown", "bonus"), ("bad", 1, "status", "unknown"),
            ("bad", -1, "status", "bonus"), ("bad", 1, "status", "penalty"),
        ):
            with self.subTest(fields=fields), self.assertRaises(PF2eCheckError):
                Modifier(*fields)
