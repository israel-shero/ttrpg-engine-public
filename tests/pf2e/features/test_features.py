"""Tests for PF2e class features and exploration actions (PF-02)."""

from __future__ import annotations

import unittest

from ttrpg_engine.rulesets.pf2e.features import (
    AthleticsShove,
    Demoralize,
    DoubleSlice,
    DruidOrder,
    Familiar,
    HealLivingTarget,
    MedicineAction,
    OrderType,
    ReactiveStrike,
    ShieldBlock,
    ShieldRaise,
    StealthAction,
    SuddenCharge,
    SurvivalTrack,
    double_slice_damage,
)
from ttrpg_engine.rulesets.pf2e.features.druid import DruidFeatureError
from ttrpg_engine.rulesets.pf2e.features.exploration import ExplorationError
from ttrpg_engine.rulesets.pf2e.features.fighter import FighterFeatureError




class TestFighterFeatures(unittest.TestCase):
    def test_sudden_charge_creation(self) -> None:
        charge = SuddenCharge(weapon_id="longsword", stride_feet=25)
        self.assertEqual(charge.actions, 2)
        self.assertEqual(charge.stride_feet, 25)

    def test_sudden_charge_requires_weapon(self) -> None:
        with self.assertRaises(FighterFeatureError):
            SuddenCharge(weapon_id="", stride_feet=25)

    def test_double_slice_creation(self) -> None:
        ds = DoubleSlice(
            primary_weapon_id="longsword",
            secondary_weapon_id="shortsword",
        )
        self.assertEqual(ds.actions, 2)
        self.assertTrue(ds.requires_two_weapons)

    def test_double_slice_rejects_same_weapon(self) -> None:
        with self.assertRaises(FighterFeatureError):
            DoubleSlice("longsword", "longsword")

    def test_reactive_strike_creation(self) -> None:
        rs = ReactiveStrike(weapon_id="longsword", reach_feet=5)
        self.assertEqual(rs.actions, 0)
        self.assertTrue(rs.is_reaction)

    def test_reactive_strike_requires_weapon(self) -> None:
        with self.assertRaises(FighterFeatureError):
            ReactiveStrike(weapon_id="", reach_feet=5)

    def test_shield_raise_creation(self) -> None:
        raise_shield = ShieldRaise(shield_id="steel_shield", ac_bonus=2)
        self.assertEqual(raise_shield.actions, 1)
        self.assertEqual(raise_shield.ac_bonus, 2)

    def test_shield_raise_rejects_invalid_bonus(self) -> None:
        with self.assertRaises(FighterFeatureError):
            ShieldRaise(shield_id="steel_shield", ac_bonus=0)
        with self.assertRaises(FighterFeatureError):
            ShieldRaise(shield_id="steel_shield", ac_bonus=5)

    def test_shield_block_creation(self) -> None:
        block = ShieldBlock(shield_id="steel_shield", hardness=5)
        self.assertEqual(block.actions, 0)
        self.assertTrue(block.is_reaction)
        self.assertEqual(block.hardness, 5)

    def test_shield_block_reduce_damage(self) -> None:
        block = ShieldBlock(shield_id="steel_shield", hardness=5)
        self.assertEqual(block.reduce_damage(10), 5)
        self.assertEqual(block.reduce_damage(3), 0)
        self.assertEqual(block.reduce_damage(5), 0)

    def test_shield_block_rejects_invalid_hardness(self) -> None:
        with self.assertRaises(FighterFeatureError):
            ShieldBlock(shield_id="steel_shield", hardness=-1)
        with self.assertRaises(FighterFeatureError):
            ShieldBlock(shield_id="steel_shield", hardness=21)

    def test_double_slice_damage_expression(self) -> None:
        expr = double_slice_damage(1, 8, 1, 6, 2)
        self.assertEqual(expr, "1d8+1d6+2")

    def test_double_slice_damage_no_precision(self) -> None:
        expr = double_slice_damage(1, 8, 1, 6)
        self.assertEqual(expr, "1d8+1d6")

    def test_double_slice_damage_rejects_invalid(self) -> None:
        with self.assertRaises(FighterFeatureError):
            double_slice_damage(0, 8, 1, 6)
        with self.assertRaises(FighterFeatureError):
            double_slice_damage(1, 8, 0, 6)

    def test_reaction_trigger_bounds(self) -> None:
        strike = ReactiveStrike("sword")
        self.assertTrue(strike.can_trigger(trigger="manipulate", distance_feet=5, reaction_available=True))
        for trigger, distance, available in (("step", 5, True), ("move", 10, True), ("move", 5, False)):
            self.assertFalse(strike.can_trigger(trigger=trigger, distance_feet=distance,
                                                reaction_available=available))
        block = ShieldBlock("shield", 5)
        state = dict(raised=True, usable=True, physical_attack=True, reaction_available=True)
        self.assertTrue(block.can_trigger(**state))
        for flag in state:
            self.assertFalse(block.can_trigger(**(state | {flag: False})))


class TestDruidFeatures(unittest.TestCase):
    def test_druid_order_creation(self) -> None:
        order = DruidOrder(order=OrderType.ANIMAL, level=5)
        self.assertEqual(order.order, OrderType.ANIMAL)
        self.assertEqual(order.level, 5)
        self.assertEqual(order.trained_skill, "Athletics")

    def test_druid_order_trained_skills(self) -> None:
        self.assertEqual(DruidOrder(OrderType.LEAF, 1).trained_skill, "Diplomacy")
        self.assertEqual(DruidOrder(OrderType.LAND, 1).trained_skill, "Survival")
        self.assertEqual(DruidOrder(OrderType.STORM, 1).trained_skill, "Acrobatics")
        self.assertEqual(DruidOrder(OrderType.WILD, 1).trained_skill, "Intimidation")

    def test_druid_order_rejects_invalid(self) -> None:
        with self.assertRaises(DruidFeatureError):
            DruidOrder(order="invalid", level=1)  # type: ignore

    def test_familiar_creation(self) -> None:
        familiar = Familiar(
            familiar_id="owl",
            name="Hoot",
            level=3,
            abilities=("speak_with_animals",),
        )
        self.assertEqual(familiar.name, "Hoot")
        self.assertEqual(familiar.level, 3)
        self.assertTrue(familiar.can_use_ability("speak_with_animals"))
        self.assertFalse(familiar.can_use_ability("fly"))

    def test_familiar_requires_name(self) -> None:
        with self.assertRaises(DruidFeatureError):
            Familiar(familiar_id="owl", name="", level=1)

    def test_familiar_rejects_invalid_level(self) -> None:
        with self.assertRaises(DruidFeatureError):
            Familiar(familiar_id="owl", name="Hoot", level=0)
        with self.assertRaises(DruidFeatureError):
            Familiar(familiar_id="owl", name="Hoot", level=21)

    def test_single_target_heal_cost_and_heightening(self) -> None:
        touch = HealLivingTarget(rank=1, actions=1)
        self.assertEqual(touch.healing_expression, "1d8")
        state = dict(distance_feet=5, touch_reachable=True, living=True, actions_remaining=2)
        touch.validate_use(**state)
        with self.assertRaises(DruidFeatureError):
            touch.validate_use(**(state | {"touch_reachable": False}))
        ranged = HealLivingTarget(rank=2, actions=2)
        ranged.validate_use(**(state | {"distance_feet": 30, "touch_reachable": False}))
        self.assertEqual(ranged.healing_expression, "2d8+16")
        for change in ({"distance_feet": 35}, {"living": False}, {"actions_remaining": 1}):
            with self.assertRaises(DruidFeatureError):
                ranged.validate_use(**(state | change))
        with self.assertRaises(DruidFeatureError):
            HealLivingTarget(rank=1, actions=3)


class TestExplorationActions(unittest.TestCase):
    def test_survival_track_creation(self) -> None:
        track = SurvivalTrack(proficiency_bonus=5, dc=15)
        self.assertEqual(track.actions, 0)
        self.assertEqual(track.dc, 15)

    def test_survival_track_rejects_invalid(self) -> None:
        with self.assertRaises(ExplorationError):
            SurvivalTrack(proficiency_bonus=0, dc=-1)
        with self.assertRaises(ExplorationError):
            SurvivalTrack(proficiency_bonus=0, dc=101)

    def test_athletics_shove_creation(self) -> None:
        shove = AthleticsShove(attack_bonus=7, dc=18)
        self.assertEqual(shove.actions, 1)
        self.assertEqual(shove.attack_bonus, 7)

    def test_athletics_shove_distance(self) -> None:
        shove = AthleticsShove(attack_bonus=7, dc=18)
        self.assertEqual(shove.shove_distance("critical_failure"), 0)
        self.assertEqual(shove.shove_distance("failure"), 0)
        self.assertEqual(shove.shove_distance("success"), 5)
        self.assertEqual(shove.shove_distance("critical_success"), 10)

    def test_demoralize_creation(self) -> None:
        demoralize = Demoralize(intimidation_bonus=5, will_dc=15, level=3)
        self.assertEqual(demoralize.actions, 1)
        self.assertEqual(demoralize.level, 3)

    def test_demoralize_frightened_value(self) -> None:
        demoralize = Demoralize(intimidation_bonus=5, will_dc=15, level=3)
        self.assertEqual(demoralize.frightened_value("critical_failure"), 0)
        self.assertEqual(demoralize.frightened_value("failure"), 0)
        self.assertEqual(demoralize.frightened_value("success"), 1)
        self.assertEqual(demoralize.frightened_value("critical_success"), 2)

    def test_stealth_creation(self) -> None:
        stealth = StealthAction(stealth_bonus=5, perception_dc=15)
        self.assertEqual(stealth.actions, 0)

    def test_stealth_rejects_invalid(self) -> None:
        with self.assertRaises(ExplorationError):
            StealthAction(stealth_bonus=0, perception_dc=-1)

    def test_stealth_encounter_actions(self) -> None:
        stealth = StealthAction(stealth_bonus=5, perception_dc=15)
        self.assertEqual(stealth.actions, 0)
        self.assertEqual(stealth.encounter_actions, 1)

    def test_medicine_creation(self) -> None:
        medicine = MedicineAction(medicine_bonus=5, dc=15, healing_amount=2)
        self.assertEqual(medicine.actions, 0)
        self.assertEqual(medicine.healing_amount, 2)

    def test_medicine_encounter_actions(self) -> None:
        medicine = MedicineAction(medicine_bonus=5, dc=15, healing_amount=2)
        self.assertEqual(medicine.actions, 0)
        self.assertEqual(medicine.encounter_actions, 1)

    def test_medicine_healing_for_degree(self) -> None:
        medicine = MedicineAction(medicine_bonus=5, dc=15, healing_amount=2)
        self.assertEqual(medicine.healing_for_degree("critical_failure"), 0)
        self.assertEqual(medicine.healing_for_degree("failure"), 0)
        self.assertEqual(medicine.healing_for_degree("success"), 2)
        self.assertEqual(medicine.healing_for_degree("critical_success"), 4)

    def test_medicine_rejects_invalid(self) -> None:
        with self.assertRaises(ExplorationError):
            MedicineAction(medicine_bonus=0, dc=-1)
        with self.assertRaises(ExplorationError):
            MedicineAction(medicine_bonus=0, dc=101)


if __name__ == "__main__":
    unittest.main()