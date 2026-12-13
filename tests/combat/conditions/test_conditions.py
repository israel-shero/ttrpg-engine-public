"""Tests for PF2e Remaster conditions, dying, healing, recovery, and Treat Wounds."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from ttrpg_engine.combat.conditions import (
    TREAT_WOUNDS_IMMUNITY_SECONDS,
    ConditionInstance,
    ConditionState,
    advance_turn_conditions,
    apply_condition,
    apply_damage,
    apply_healing,
    register_actor,
    replay_condition_events,
    resolve_recovery_check,
    resolve_treat_wounds,
    stabilize,
)
from ttrpg_engine.contracts import ContractError
from ttrpg_engine.events import EventEnvelope


class DeterministicTestRandomSource:
    generator_kind = "deterministic_test"

    def __init__(self, draws: list[int]) -> None:
        self._draws = iter(draws)

    def draw_die(self, sides: int) -> int:
        value = next(self._draws)
        if not 1 <= value <= sides:
            raise AssertionError(f"draw {value} out of range for d{sides}")
        return value


class TestConditionsAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.state = register_actor(ConditionState(), "synthetic-fighter", max_hp=20, current_hp=20)

    def test_frightened_decrements_at_end_of_turn_and_expires(self) -> None:
        state = apply_condition(self.state, "synthetic-fighter", ConditionInstance(name="frightened", value=2))
        self.assertEqual(state.actor("synthetic-fighter").condition_value("frightened"), 2)

        # Start of turn does not decrement frightened
        state = advance_turn_conditions(state, "synthetic-fighter", "start")
        self.assertEqual(state.actor("synthetic-fighter").condition_value("frightened"), 2)

        # End of turn decrements frightened 2 -> 1
        state = advance_turn_conditions(state, "synthetic-fighter", "end")
        self.assertEqual(state.actor("synthetic-fighter").condition_value("frightened"), 1)

        # End of next turn removes frightened 1 -> 0
        state = advance_turn_conditions(state, "synthetic-fighter", "end")
        self.assertFalse(state.actor("synthetic-fighter").has_condition("frightened"))

    def test_non_stacking_conditions_use_highest_value(self) -> None:
        state = apply_condition(
            self.state,
            "synthetic-fighter",
            ConditionInstance(name="clumsy", value=1, source_actor_id="caster-a"),
        )
        state = apply_condition(
            state,
            "synthetic-fighter",
            ConditionInstance(name="clumsy", value=3, source_actor_id="caster-b"),
        )
        self.assertEqual(state.actor("synthetic-fighter").condition_value("clumsy"), 3)

    def test_duration_round_expiration(self) -> None:
        state = apply_condition(
            self.state,
            "synthetic-fighter",
            ConditionInstance(name="off_guard", duration_rounds=2, expires_on_turn="start"),
        )
        state = advance_turn_conditions(state, "synthetic-fighter", "end")
        self.assertTrue(state.actor("synthetic-fighter").has_condition("off_guard"))
        state = advance_turn_conditions(state, "synthetic-fighter", "start")
        self.assertTrue(state.actor("synthetic-fighter").has_condition("off_guard"))
        state = advance_turn_conditions(state, "synthetic-fighter", "start")
        self.assertFalse(state.actor("synthetic-fighter").has_condition("off_guard"))

    def test_damage_temp_hp_dying_wounded_and_doomed_death(self) -> None:
        state = register_actor(ConditionState(), "synthetic-hero", max_hp=15, current_hp=10, temp_hp=5)
        state = apply_damage(state, "synthetic-hero", 15)
        hero = state.actor("synthetic-hero")
        self.assertEqual(hero.temp_hp, 0)
        self.assertEqual(hero.current_hp, 0)
        self.assertTrue(hero.has_condition("unconscious"))
        self.assertEqual(hero.condition_value("dying"), 1)

        # Stabilize -> dying removed, wounded 1
        state = stabilize(state, "synthetic-hero")
        hero = state.actor("synthetic-hero")
        self.assertFalse(hero.has_condition("dying"))
        self.assertEqual(hero.condition_value("wounded"), 1)

        # Doomed 1 lowers death threshold to 3; taking damage at 0 HP -> dying 1 + wounded 1 = 2
        state = apply_condition(state, "synthetic-hero", ConditionInstance(name="doomed", value=1))
        state = apply_damage(state, "synthetic-hero", 5)
        self.assertEqual(state.actor("synthetic-hero").condition_value("dying"), 2)

        # Another hit -> dying 3 >= max_dying (3) -> dead
        state = apply_damage(state, "synthetic-hero", 1)
        self.assertTrue(state.actor("synthetic-hero").dead)

        with self.assertRaises(ContractError):
            apply_healing(state, "synthetic-hero", 10)

    def test_recovery_check_stabilization_and_death(self) -> None:
        state = apply_damage(self.state, "synthetic-fighter", 20)
        self.assertEqual(state.actor("synthetic-fighter").condition_value("dying"), 1)

        # DC is 11; roll 11 -> Success -> dying 0 -> stabilized (wounded 1)
        rng = DeterministicTestRandomSource([11])
        outcome = resolve_recovery_check(state, "synthetic-fighter", rng=rng)
        self.assertEqual(outcome.degree, "success")
        self.assertTrue(outcome.stabilized)
        self.assertFalse(outcome.dead)
        self.assertEqual(outcome.state.actor("synthetic-fighter").condition_value("wounded"), 1)

    def test_default_recovery_path_uses_check_receipt(self) -> None:
        from ttrpg_engine.randomness.dice import _roll_dice

        state = apply_damage(self.state, "synthetic-fighter", 20)
        with patch("ttrpg_engine.rulesets.pf2e.checks.resolver.roll_dice",
                   return_value=_roll_dice("1d20", DeterministicTestRandomSource([20]))):
            outcome = resolve_recovery_check(state, "synthetic-fighter")
        self.assertEqual(outcome.die, 20)
        self.assertEqual(outcome.degree, "critical_success")
        self.assertTrue(outcome.stabilized)

    def test_default_treat_wounds_path_uses_check_receipt(self) -> None:
        from ttrpg_engine.randomness.dice import _roll_dice

        state = apply_damage(self.state, "synthetic-fighter", 10)
        with patch("ttrpg_engine.rulesets.pf2e.checks.resolver.roll_dice",
                   return_value=_roll_dice("1d20", DeterministicTestRandomSource([15]))), patch(
                       "ttrpg_engine.combat.conditions.service.roll_dice",
                       return_value=_roll_dice("2d8", DeterministicTestRandomSource([4, 5]))):
            outcome = resolve_treat_wounds(state, "synthetic-fighter", medicine_modifier=5,
                                           in_world_time=1000)
        self.assertEqual((outcome.die, outcome.total, outcome.degree), (15, 20, "success"))
        self.assertEqual(outcome.healed, 9)
        self.assertEqual(outcome.state.actor("synthetic-fighter").current_hp, 19)

    def test_healing_capped_at_max_hp_and_preserves_wounded(self) -> None:
        state = apply_damage(self.state, "synthetic-fighter", 20)
        state = stabilize(state, "synthetic-fighter")
        state = apply_healing(state, "synthetic-fighter", 50)
        fighter = state.actor("synthetic-fighter")
        self.assertEqual(fighter.current_hp, 20)
        self.assertFalse(fighter.has_condition("dying"))
        self.assertFalse(fighter.has_condition("unconscious"))
        self.assertEqual(fighter.condition_value("wounded"), 1)

    def test_treat_wounds_immunity_and_restorative_cap(self) -> None:
        state = apply_damage(self.state, "synthetic-fighter", 20)
        state = stabilize(state, "synthetic-fighter")
        # Roll 15 + 5 = 20 vs DC 15 -> Success (2d8 = 4+5 = 9), removes wounded
        rng = DeterministicTestRandomSource([15, 4, 5])
        outcome = resolve_treat_wounds(
            state,
            "synthetic-fighter",
            medicine_modifier=5,
            dc=15,
            in_world_time=1000,
            rng=rng,
        )
        self.assertEqual(outcome.degree, "success")
        self.assertEqual(outcome.healed, 9)
        self.assertTrue(outcome.wounded_removed)
        self.assertEqual(outcome.immune_until, 1000 + TREAT_WOUNDS_IMMUNITY_SECONDS)
        self.assertEqual(outcome.state.actor("synthetic-fighter").current_hp, 9)
        self.assertFalse(outcome.state.actor("synthetic-fighter").has_condition("wounded"))

        # Retry before 1 hour expires -> rejected
        with self.assertRaises(ContractError):
            resolve_treat_wounds(
                outcome.state,
                "synthetic-fighter",
                medicine_modifier=5,
                dc=15,
                in_world_time=1000 + 1800,
                rng=DeterministicTestRandomSource([15, 4, 5]),
            )

    def test_replay_preserves_conditions_and_immunity(self) -> None:
        from ttrpg_engine.combat.conditions import RULES_SOURCE

        def make_event(seq: int, etype: str, t: int, payload: dict[str, object]) -> EventEnvelope:
            return EventEnvelope(
                schema_version=1,
                campaign_id="camp-1",
                sequence=seq,
                event_id=f"evt-{seq}",
                causation_id=None,
                receipt_id=None,
                event_type=etype,
                actor_id="synthetic-fighter",
                rules_version="2023-remaster",
                rules_source=RULES_SOURCE,
                in_world_time=t,
                visibility="public",
                payload=payload,
            )

        events = [
            make_event(
                1,
                "combat.condition.register_actor",
                0,
                {"actor_id": "synthetic-fighter", "max_hp": 20, "current_hp": 20},
            ),
            make_event(
                2,
                "combat.condition.damage",
                6,
                {"actor_id": "synthetic-fighter", "amount": 20},
            ),
            make_event(
                3,
                "combat.condition.recovery",
                12,
                {"actor_id": "synthetic-fighter", "dying_delta": -1},
            ),
            make_event(
                4,
                "combat.condition.treat_wounds",
                600,
                {
                    "actor_id": "synthetic-fighter",
                    "immune_until": 4200,
                    "heal_amount": 10,
                    "remove_wounded": True,
                },
            ),
        ]
        replayed = replay_condition_events(events)
        fighter = replayed.actor("synthetic-fighter")
        self.assertEqual(fighter.current_hp, 10)
        self.assertFalse(fighter.has_condition("dying"))
        self.assertFalse(fighter.has_condition("wounded"))
        self.assertEqual(fighter.treat_wounds_immune_until, 4200)


if __name__ == "__main__":
    unittest.main()
