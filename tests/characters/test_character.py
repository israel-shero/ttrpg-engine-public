from dataclasses import replace
import unittest

from ttrpg_engine.characters import (
    Ancestry,
    Armor,
    Attribute,
    Background,
    CharacterChoices,
    CharacterClass,
    CharacterSheet,
    CurrentResources,
    DefenseRanks,
    Feat,
    Proficiency,
    RulesConfig,
    Skill,
    derive_level_one,
)
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord

STR = Attribute.STRENGTH
DEX = Attribute.DEXTERITY
CON = Attribute.CONSTITUTION
INT = Attribute.INTELLIGENCE
WIS = Attribute.WISDOM
CHA = Attribute.CHARISMA
TRAINED = Proficiency.TRAINED
EXPERT = Proficiency.EXPERT
UNTRAINED = Proficiency.UNTRAINED


def choices() -> CharacterChoices:
    return CharacterChoices(
        level=1,
        ancestry=Ancestry(
            "synthetic-ancestry",
            (frozenset({CON}), frozenset({WIS}), frozenset(Attribute)),
            (CHA,),
            hit_points=8,
            land_speed=25,
            senses=("synthetic-sense",),
            languages=("synthetic-language",),
        ),
        background=Background("synthetic-background", frozenset({DEX, WIS})),
        character_class=CharacterClass(
            "synthetic-class",
            frozenset({DEX, STR}),
            hit_points_per_level=8,
            defenses=DefenseRanks(EXPERT, TRAINED, TRAINED, TRAINED),
        ),
        ancestry_boosts=(CON, WIS, DEX),
        background_boosts=(DEX, CON),
        class_boost=DEX,
        free_boosts=(DEX, CON, WIS, STR),
        skills=(Skill("synthetic-skill", DEX, TRAINED), Skill("other-skill", CHA, UNTRAINED)),
        armor=Armor(TRAINED, item_bonus=3, dexterity_cap=2),
    )


class CharacterTests(unittest.TestCase):
    def test_standard_choices_recompute_base_statistics(self) -> None:
        sheet = CharacterSheet(choices(), CurrentResources(12))
        stats = sheet.statistics
        self.assertEqual(dict(stats.attributes), {STR: 1, DEX: 4, CON: 3, INT: 0, WIS: 2, CHA: -1})
        self.assertEqual(dict(stats.skills), {"synthetic-skill": 7, "other-skill": -1})
        self.assertEqual((stats.fortitude, stats.reflex, stats.will, stats.perception), (8, 7, 5, 5))
        self.assertEqual((stats.armor_class, stats.max_hit_points, stats.land_speed), (18, 19, 25))
        self.assertEqual(stats.senses, ("synthetic-sense",))
        self.assertEqual(stats.languages, ("synthetic-language",))
        self.assertEqual(sheet.resources.hit_points, 12)
        self.assertEqual(sheet.mechanics_source.version, "first-printing-fall-2024-errata")

    def test_alternate_ancestry_replaces_both_boosts_and_flaws(self) -> None:
        alternate = replace(
            choices(),
            alternate_ancestry_boosts=True,
            ancestry_boosts=(CHA, INT),
            armor=Armor(UNTRAINED),
        )
        sheet = CharacterSheet(alternate, CurrentResources(0))
        stats = sheet.statistics
        self.assertEqual(dict(stats.attributes), {STR: 1, DEX: 3, CON: 2, INT: 1, WIS: 1, CHA: 1})
        self.assertEqual((stats.armor_class, stats.max_hit_points), (13, 18))
        self.assertEqual(sheet.resources.hit_points, 0)

    def test_ancestry_flaw_can_be_offset_by_a_free_boost(self) -> None:
        stats = derive_level_one(replace(choices(), ancestry_boosts=(CON, WIS, CHA)))
        self.assertEqual(dict(stats.attributes)[CHA], 0)

    def test_unknown_values_are_preserved(self) -> None:
        selected = choices()
        stats = CharacterSheet(
            replace(
                selected,
                ancestry=replace(selected.ancestry, senses=(), languages=None, land_speed=None),
                character_class=replace(
                    selected.character_class,
                    hit_points_per_level=None,
                    defenses=DefenseRanks(None, UNTRAINED, TRAINED, EXPERT),
                ),
                skills=(Skill("unknown-skill", WIS, None),),
                armor=Armor(None),
            )
        )
        self.assertIsNone(stats.statistics.max_hit_points)
        self.assertIsNone(stats.resources.hit_points)
        self.assertIsNone(stats.statistics.armor_class)
        self.assertIsNone(stats.statistics.fortitude)
        self.assertEqual(stats.statistics.reflex, 4)
        self.assertEqual(dict(stats.statistics.skills), {"unknown-skill": None})
        self.assertIsNone(stats.statistics.land_speed)
        self.assertIsNone(stats.statistics.languages)
        self.assertEqual(stats.statistics.senses, ())
        self.assertIsNone(CharacterSheet(replace(selected, armor=None)).statistics.armor_class)

    def test_invalid_choices_and_resource_totals(self) -> None:
        selected = choices()
        for invalid, error in (
            (replace(selected, ancestry_boosts=(DEX, WIS, CON)), "invalid ancestry"),
            (replace(selected, ancestry_boosts=(CON, WIS, CON)), "duplicate ancestry"),
            (replace(selected, background_boosts=(STR, WIS)), "invalid background"),
            (replace(selected, background_boosts=(DEX, DEX)), "duplicate background"),
            (replace(selected, class_boost=INT), "invalid class"),
            (replace(selected, free_boosts=(STR, DEX, WIS)), "wrong number"),
            (replace(selected, free_boosts=(DEX, DEX, WIS, STR)), "duplicate free"),
            (replace(selected, level=2), "supports level 1"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                CharacterSheet(invalid)
        with self.assertRaisesRegex(ValueError, "skill selection"):
            replace(selected, skills=selected.skills * 2)
        with self.assertRaisesRegex(ValueError, "exceeds maximum"):
            CharacterSheet(selected, CurrentResources(20))
        with self.assertRaisesRegex(ValueError, "current HP"):
            CurrentResources(-1)
        with self.assertRaisesRegex(ValueError, "level"):
            replace(selected, level=True)

    def test_feat_prerequisites_and_duplicate_choices(self) -> None:
        selected = choices()
        first = Feat("first-feat", attribute_minimums=((DEX, 4),))
        second = Feat(
            "second-feat",
            skill_minimums=(("synthetic-skill", TRAINED),),
            required_feats=(first.feat_id,),
        )
        CharacterSheet(replace(selected, feats=(first, second)))
        for invalid in (
            (second, first),
            (replace(first, attribute_minimums=((WIS, 3),)),),
            (replace(first, minimum_level=2),),
            (replace(second, required_feats=(), skill_minimums=(("missing", TRAINED),)),),
            (replace(second, required_feats=(), skill_minimums=(("other-skill", TRAINED),)),),
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "prerequisite"):
                CharacterSheet(replace(selected, feats=invalid))
        for duplicate in ((first, first), (first, replace(first, repeatable=True))):
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ValueError, "duplicate"):
                CharacterSheet(replace(selected, feats=duplicate))
        repeatable = replace(first, repeatable=True)
        CharacterSheet(replace(selected, feats=(repeatable, repeatable)))

    def test_rules_config_keeps_campaign_options_explicit(self) -> None:
        house_rule = RuleRecord(
            "synthetic-house-rule",
            "pf2e-remaster",
            "1",
            RuleOrigin.HOUSE_RULE,
            "project original",
            campaign_id="synthetic-campaign",
        )
        config = RulesConfig(free_archetype=True, house_rules=(house_rule,))
        sheet = CharacterSheet(choices(), rules=config)
        self.assertEqual(sheet.rules.house_rules, (house_rule,))
        self.assertEqual(sheet.statistics, CharacterSheet(choices()).statistics)
        self.assertFalse(config.has_free_archetype_slot(1))
        self.assertTrue(config.has_free_archetype_slot(2))
        self.assertFalse(config.has_free_archetype_slot(3))
        self.assertTrue(config.has_free_archetype_slot(20))
        self.assertFalse(RulesConfig().has_free_archetype_slot(2))
        with self.assertRaisesRegex(ValueError, "duplicate house rule"):
            RulesConfig(house_rules=(house_rule, house_rule))
        with self.assertRaisesRegex(ValueError, "same campaign"):
            RulesConfig(
                house_rules=(house_rule, replace(house_rule, rule_id="other", campaign_id="different"))
            )
        with self.assertRaisesRegex(ValueError, "house-rule records"):
            RulesConfig(house_rules=(sheet.mechanics_source,))

    def test_proficiency_bonus_model(self) -> None:
        self.assertEqual([rank.bonus(7) for rank in Proficiency], [0, 9, 11, 13, 15])
        with self.assertRaisesRegex(ValueError, "level"):
            TRAINED.bonus(21)
