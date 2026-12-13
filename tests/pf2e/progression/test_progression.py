from dataclasses import replace
import unittest
from unittest.mock import Mock

from tests.characters.test_character import choices
from ttrpg_engine.characters import PLAYER_CORE, Attribute, CharacterSheet, Proficiency, RulesConfig
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.pf2e.progression import (
    FREE_ARCHETYPE_SLOT,
    AllOf,
    AnyOf,
    AttributeMinimum,
    BuildFacts,
    ChoiceSlot,
    Feature,
    FeatureKind,
    FeatureRef,
    HasFeature,
    HasTag,
    LevelPlan,
    Progression,
    Retraining,
    Selection,
    SkillMinimum,
)


def source(rule_id: str) -> RuleRecord:
    return RuleRecord(rule_id, PLAYER_CORE.edition, "1", RuleOrigin.PROJECT_ORIGINAL, "synthetic")


def kinds(*values: FeatureKind) -> frozenset[FeatureKind]:
    return frozenset(values)


CLASS_FEAT = kinds(FeatureKind.CLASS_FEAT)
SKILL_FEAT = kinds(FeatureKind.SKILL_FEAT)
GRANT = Feature(source("fixed"), kinds(FeatureKind.CLASS_FEATURE))
FOUNDATION = Feature(source("foundation"), CLASS_FEAT)
ALTERNATIVE = Feature(source("alternative"), CLASS_FEAT)
LATE = Feature(source("late"), CLASS_FEAT, minimum_level=2)
FOLLOWUP = Feature(
    source("followup"),
    CLASS_FEAT,
    minimum_level=2,
    prerequisite=AllOf((
        HasFeature("foundation"),
        HasFeature("fixed"),
        AnyOf((HasTag("special-access"), SkillMinimum("sample-skill", Proficiency.TRAINED))),
        AttributeMinimum(Attribute.WISDOM, 1),
    )),
)
ARCHETYPE = Feature(
    source("archetype"), kinds(FeatureKind.ARCHETYPE_FEAT, FeatureKind.SKILL_FEAT),
    minimum_level=2, prerequisite=HasFeature("followup"),
)
FEATURES = (GRANT, FOUNDATION, ALTERNATIVE, LATE, FOLLOWUP, ARCHETYPE)
LEVEL_ONE = LevelPlan(
    BuildFacts(),
    (ChoiceSlot("first", CLASS_FEAT),),
    (GRANT.ref,),
)
LEVEL_TWO = LevelPlan(
    BuildFacts(attributes=((Attribute.WISDOM, 1),), skills=(("sample-skill", Proficiency.TRAINED),)),
    (ChoiceSlot("second", CLASS_FEAT),),
)


class ProgressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plans = {1: LEVEL_ONE, 2: LEVEL_TWO, 3: LevelPlan(BuildFacts())}
        self.engine = Progression(FEATURES, self.plans)
        self.initial = self.engine.start((Selection("first", FOUNDATION.ref),))
        self.ready = self.engine.award_xp(self.initial, 1375)
        self.followup = (Selection("second", FOLLOWUP.ref),)

    def test_advancement_requires_xp_and_every_explicit_choice(self) -> None:
        with self.assertRaisesRegex(ValueError, "insufficient XP"):
            self.engine.advance(self.initial, self.followup)
        for selections in ((), self.followup * 2, (Selection("other", FOLLOWUP.ref),)):
            with self.subTest(selections=selections), self.assertRaises(ValueError):
                self.engine.advance(self.ready, selections)
        result = self.engine.advance(self.ready, self.followup)
        self.assertEqual((result.level, result.xp), (2, 375))
        self.assertEqual(self.ready.xp, 1375)
        self.assertEqual(
            self.engine.capabilities(result), (GRANT.ref, FOUNDATION.ref, FOLLOWUP.ref)
        )
        result = self.engine.advance(self.engine.award_xp(result, 625), ())
        self.assertEqual((result.level, result.xp), (3, 0))

    def test_recommendations_cannot_promote_illegal_features(self) -> None:
        options = self.engine.options(
            self.initial, "second", recommendations=(ARCHETYPE.ref, FOLLOWUP.ref, FOLLOWUP.ref)
        )
        self.assertEqual(options.legal, (ALTERNATIVE.ref, LATE.ref, FOLLOWUP.ref))
        self.assertEqual(options.recommended, (FOLLOWUP.ref,))
        self.assertEqual(self.initial.level, 1)

    def test_build_facts_use_sheet_attribute_modifiers_and_skill_ranks(self) -> None:
        facts = BuildFacts.from_sheet(
            CharacterSheet(choices()), tags=frozenset({"sample-access"})
        )
        self.assertEqual(dict(facts.attributes)[Attribute.DEXTERITY], 4)
        self.assertEqual(dict(facts.skills)["synthetic-skill"], Proficiency.TRAINED)
        self.assertEqual(facts.tags, {
            "ancestry:synthetic-ancestry", "background:synthetic-background",
            "class:synthetic-class", "sample-access",
        })

    def test_awards_and_level_bounds(self) -> None:
        for amount in (0, -1, True):
            with self.subTest(amount=amount), self.assertRaisesRegex(ValueError, "positive integer"):
                self.engine.award_xp(self.initial, amount)
        with self.assertRaisesRegex(ValueError, "missing advancement plan"):
            self.engine.slots(4)
        engine = Progression((), {level: LevelPlan(BuildFacts()) for level in range(1, 21)})
        progress = engine.start((), xp=20000)
        for _ in range(19):
            progress = engine.advance(progress, ())
        self.assertEqual((progress.level, progress.xp), (20, 1000))
        with self.assertRaisesRegex(ValueError, "maximum level"):
            engine.advance(progress, ())

    def test_unknown_version_and_unmet_prerequisites_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown feature version"):
            self.engine.advance(self.ready, (Selection("second", FeatureRef("followup", "2")),))
        nobody = self.engine.start((Selection("first", ALTERNATIVE.ref),), xp=1000)
        with self.assertRaisesRegex(ValueError, "ineligible feature"):
            self.engine.advance(nobody, self.followup)
        plan = replace(LEVEL_TWO, facts=BuildFacts(attributes=((Attribute.WISDOM, 1),)))
        engine = Progression(FEATURES, {1: LEVEL_ONE, 2: plan})
        with self.assertRaisesRegex(ValueError, "ineligible feature"):
            engine.advance(self.ready, self.followup)
        alternate_facts = replace(plan.facts, tags=frozenset({"special-access"}))
        engine = Progression(FEATURES, {1: LEVEL_ONE, 2: replace(plan, facts=alternate_facts)})
        self.assertEqual(engine.advance(self.ready, self.followup).level, 2)

    def test_free_archetype_slot_is_explicit_at_even_levels(self) -> None:
        plans = {level: LevelPlan(BuildFacts()) for level in range(1, 21)}
        plans.update(self.plans)
        engine = Progression(FEATURES, plans, RulesConfig(free_archetype=True))
        expected = [level for level in range(1, 21) if level % 2 == 0]
        actual = [
            level for level in range(1, 21)
            if FREE_ARCHETYPE_SLOT in {slot.slot_id for slot in engine.slots(level)}
        ]
        self.assertEqual(actual, expected)
        free_choice = Selection(FREE_ARCHETYPE_SLOT, ARCHETYPE.ref)
        with self.assertRaisesRegex(ValueError, "wrong choice slots"):
            engine.advance(self.ready, self.followup)
        with self.assertRaisesRegex(ValueError, "ineligible feature"):
            engine.advance(self.ready, (free_choice, *self.followup))
        self.assertEqual(engine.options(self.ready, FREE_ARCHETYPE_SLOT).legal, ())
        options = engine.options(self.ready, FREE_ARCHETYPE_SLOT, prior_choices=self.followup)
        self.assertEqual(options.legal, (ARCHETYPE.ref,))
        with self.assertRaisesRegex(ValueError, "ineligible feature"):
            engine.advance(self.ready, (*self.followup, Selection(FREE_ARCHETYPE_SLOT, LATE.ref)))
        self.assertIn(ARCHETYPE.ref, engine.capabilities(engine.advance(
            self.ready, (*self.followup, free_choice)
        )))
        self.assertEqual(self.engine.slots(2), LEVEL_TWO.slots)

    def test_retraining_uses_original_level_and_preserves_dependent_choices(self) -> None:
        advanced = self.engine.advance(self.ready, self.followup)
        approval = Mock(return_value=True)
        request = Retraining(1, "first", LATE.ref, "approval")
        with self.assertRaisesRegex(ValueError, "ineligible feature.*level 1"):
            self.engine.retrain(advanced, request, verify_gm_authorization=approval)
        request = replace(request, replacement=ALTERNATIVE.ref)
        with self.assertRaisesRegex(ValueError, "ineligible feature.*level 2"):
            self.engine.retrain(advanced, request, verify_gm_authorization=approval)
        approval.assert_not_called()
        self.assertEqual(self.engine.capabilities(advanced)[1], FOUNDATION.ref)

    def test_retraining_requires_bound_approval(self) -> None:
        request = Retraining(1, "first", ALTERNATIVE.ref, "approval")
        for response in (False, 1):
            approval = Mock(return_value=response)
            with self.assertRaisesRegex(ValueError, "requires GM authorization"):
                self.engine.retrain(self.ready, request, verify_gm_authorization=approval)
            approval.assert_called_once_with(self.ready, request)

        approval = Mock(return_value=True)
        result = self.engine.retrain(self.ready, request, verify_gm_authorization=approval)
        approval.assert_called_once_with(self.ready, request)
        self.assertEqual(result.xp, self.ready.xp)
        self.assertEqual(self.engine.capabilities(result), (GRANT.ref, ALTERNATIVE.ref))
        self.assertEqual(self.engine.capabilities(self.ready), (GRANT.ref, FOUNDATION.ref))

    def test_nonretrainable_choice_and_fixed_class_grant(self) -> None:
        plan = replace(LEVEL_ONE, slots=(ChoiceSlot("first", CLASS_FEAT, retrainable=False),))
        engine = Progression(FEATURES, {1: plan})
        for slot in ("first", "fixed"):
            request = Retraining(1, slot, ALTERNATIVE.ref, "approval")
            with self.assertRaisesRegex(ValueError, "cannot be retrained"):
                engine.retrain(self.initial, request, verify_gm_authorization=Mock())

    def test_repeatability_requires_same_version(self) -> None:
        original = replace(FOUNDATION, repeatable=True)
        second_version = replace(original, source=replace(original.source, version="2"))
        engine = Progression(
            (*FEATURES[2:], GRANT, original, second_version), self.plans
        )
        duplicate = (Selection("second", original.ref),)
        with self.assertRaisesRegex(ValueError, "ineligible feature"):
            self.engine.advance(self.ready, duplicate)
        result = engine.advance(self.ready, duplicate)
        self.assertEqual(engine.capabilities(result).count(original.ref), 2)
        with self.assertRaisesRegex(ValueError, "ineligible feature"):
            engine.advance(self.ready, (Selection("second", second_version.ref),))

    def test_catalog_rejects_duplicate_versions_and_unconfigured_house_rules(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate feature version"):
            Progression((FOUNDATION, FOUNDATION), self.plans)
        house_source = replace(FOUNDATION.source, origin=RuleOrigin.HOUSE_RULE, campaign_id="test")
        with self.assertRaisesRegex(ValueError, "unconfigured house rule"):
            Progression((GRANT, replace(FOUNDATION, source=house_source)), self.plans)
        engine = Progression(
            (GRANT, replace(FOUNDATION, source=house_source)),
            self.plans,
            RulesConfig(house_rules=(house_source,)),
        )
        self.assertEqual(engine.start((Selection("first", FOUNDATION.ref),)).level, 1)
