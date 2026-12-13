from dataclasses import replace
from unittest.mock import Mock

import pytest

from tests.pf2e.checks.test_resolver import resolve_with_draws
from ttrpg_engine.characters import PLAYER_CORE, Attribute, Proficiency, RulesConfig
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.pf2e.checks import Modifier, resolve_typed_modifiers
from ttrpg_engine.rulesets.pf2e.progression import (
    FREE_ARCHETYPE_SLOT,
    BuildFacts,
    ChoiceSlot,
    Feature,
    FeatureKind,
    LevelPlan,
    Progression,
    Retraining,
    Selection,
)
from ttrpg_engine.rulesets.pf2e.progression.acrobat import (
    ACROBAT_DEDICATION,
    ACROBAT_FEATURES,
    CONTORTIONIST,
    DODGE_AWAY,
    GRACEFUL_LEAPER,
    acrobat_benefits,
)

SYNTHETIC_DEDICATION = Feature(
    RuleRecord(
        "sample-other-dedication", PLAYER_CORE.edition, "1",
        RuleOrigin.PROJECT_ORIGINAL, "synthetic",
    ),
    frozenset((FeatureKind.ARCHETYPE_FEAT, FeatureKind.CLASS_FEAT)),
    minimum_level=2,
    archetype_id="sample-other",
    dedication=True,
)
SKILL_SLOT = ChoiceSlot("skill", frozenset((FeatureKind.SKILL_FEAT,)))
CLASS_SLOT = ChoiceSlot("class", frozenset((FeatureKind.CLASS_FEAT,)))
FACTS = BuildFacts(
    attributes=((Attribute.DEXTERITY, 2),),
    skills=(("acrobatics", Proficiency.TRAINED), ("athletics", Proficiency.TRAINED)),
)


def progression(*, free_archetype=True, facts=FACTS, end=8, extra=(), slots=None, pack=True):
    choices = {7: (SKILL_SLOT,)} if slots is None else slots
    return Progression(
        (*(ACROBAT_FEATURES if pack else ()), SYNTHETIC_DEDICATION, *extra),
        {level: LevelPlan(facts, choices.get(level, ())) for level in range(1, end + 1)},
        RulesConfig(free_archetype=free_archetype),
    )


def free_choice(feat):
    return (Selection(FREE_ARCHETYPE_SLOT, feat.ref),)


def reach_six(engine):
    progress = engine.start((), xp=8000)
    progress = engine.advance(progress, free_choice(ACROBAT_DEDICATION))
    progress = engine.advance(progress, ())
    progress = engine.advance(progress, free_choice(CONTORTIONIST))
    progress = engine.advance(progress, ())
    return engine.advance(progress, free_choice(DODGE_AWAY))


def test_curated_versioned_remaster_sources_only():
    assert [f.source.source_locator.split(": ")[-1] for f in ACROBAT_FEATURES] == [
        "Acrobat Dedication", "Contortionist", "Dodge Away", "Graceful Leaper",
    ]
    assert [f.source.source_url for f in ACROBAT_FEATURES] == [
        f"https://2e.aonprd.com/Feats.aspx?ID={id_}" for id_ in range(6240, 6244)
    ]
    for feat in ACROBAT_FEATURES:
        assert feat.source.origin is RuleOrigin.EXTERNAL_REFERENCE
        assert feat.source.edition == PLAYER_CORE.edition
        assert "ORC" in feat.source.license
        assert "first printing, p. 183" in feat.source.source_locator
        assert feat.ref.version == "player-core-2-first-printing-acrobat-v1"


@pytest.mark.parametrize("rank", [Proficiency.UNTRAINED, None])
def test_untrained_or_unreviewed_acrobatics_never_unlocks_dedication(rank):
    engine = progression(facts=replace(FACTS, skills=(("acrobatics", rank),)))
    progress = engine.start((), xp=1000)
    assert ACROBAT_DEDICATION.ref not in engine.options(progress, FREE_ARCHETYPE_SLOT).legal
    with pytest.raises(ValueError, match="ineligible feature"):
        engine.advance(progress, free_choice(ACROBAT_DEDICATION))


def test_opt_in_and_vanilla_class_slot():
    off = progression(pack=False)
    assert off.options(off.start(()), FREE_ARCHETYPE_SLOT).legal == (SYNTHETIC_DEDICATION.ref,)
    normal = progression(free_archetype=False, slots={2: (CLASS_SLOT,)})
    p1 = normal.start((), xp=1000)
    assert ACROBAT_DEDICATION.ref in normal.options(p1, "class").legal
    with pytest.raises(ValueError, match="unavailable choice slot"):
        normal.options(p1, FREE_ARCHETYPE_SLOT)
    p2 = normal.advance(p1, (Selection("class", ACROBAT_DEDICATION.ref),))
    assert acrobat_benefits(normal, p1).acrobatics is Proficiency.TRAINED
    assert acrobat_benefits(normal, p2).acrobatics is Proficiency.EXPERT
    assert dict(FACTS.skills)["acrobatics"] is Proficiency.TRAINED


def test_playable_free_archetype_path_and_unlock_other_dedication():
    engine = progression()
    p1 = engine.start((), xp=8000)
    p2 = engine.advance(p1, free_choice(ACROBAT_DEDICATION))
    p3 = engine.advance(p2, ())
    assert engine.options(p3, FREE_ARCHETYPE_SLOT).legal == (CONTORTIONIST.ref,)
    p4 = engine.advance(p3, free_choice(CONTORTIONIST))
    p5 = engine.advance(p4, ())
    assert engine.options(p5, FREE_ARCHETYPE_SLOT).legal == (DODGE_AWAY.ref,)
    with pytest.raises(ValueError, match="ineligible feature"):
        engine.advance(p5, free_choice(SYNTHETIC_DEDICATION))
    p6 = engine.advance(p5, free_choice(DODGE_AWAY))
    assert GRACEFUL_LEAPER.ref in engine.options(p6, "skill").legal
    p7 = engine.advance(p6, (Selection("skill", GRACEFUL_LEAPER.ref),))
    assert acrobat_benefits(engine, p7).acrobatics is Proficiency.MASTER
    p8 = engine.advance(p7, free_choice(SYNTHETIC_DEDICATION))
    assert engine.capabilities(p8) == (
        ACROBAT_DEDICATION.ref, CONTORTIONIST.ref, DODGE_AWAY.ref,
        GRACEFUL_LEAPER.ref, SYNTHETIC_DEDICATION.ref,
    )


def test_skill_feat_counts_as_distinct_followup_not_class_feat():
    engine = progression(free_archetype=False, slots={
        2: (CLASS_SLOT,), 4: (CLASS_SLOT,), 7: (SKILL_SLOT, CLASS_SLOT),
    })
    p = engine.start((), xp=7000)
    for selection in (ACROBAT_DEDICATION, None, CONTORTIONIST, None, None):
        picks = () if selection is None else (Selection("class", selection.ref),)
        p = engine.advance(p, picks)
    assert GRACEFUL_LEAPER.ref in engine.options(p, "skill").legal
    assert GRACEFUL_LEAPER.ref not in engine.options(p, "class").legal
    assert SYNTHETIC_DEDICATION.ref not in engine.options(p, "class").legal
    prior = (Selection("skill", GRACEFUL_LEAPER.ref),)
    assert SYNTHETIC_DEDICATION.ref in engine.options(p, "class", prior_choices=prior).legal
    assert engine.advance(p, (*prior, Selection("class", SYNTHETIC_DEDICATION.ref))).level == 7


def test_extra_ranks_follow_rules_timing_and_never_downgrade():
    flavor = progression(free_archetype=False, slots={2: (CLASS_SLOT,)}, end=15)
    p = flavor.start((), xp=15000)
    expected = {2: Proficiency.EXPERT, 6: Proficiency.EXPERT, 7: Proficiency.MASTER,
                14: Proficiency.MASTER, 15: Proficiency.LEGENDARY}
    while p.level < 15:
        picks = (Selection("class", ACROBAT_DEDICATION.ref),) if p.level == 1 else ()
        p = flavor.advance(p, picks)
        if p.level in expected:
            assert acrobat_benefits(flavor, p).acrobatics is expected[p.level]
    higher = progression(facts=replace(FACTS, skills=(("acrobatics", Proficiency.MASTER),)))
    p2 = higher.advance(higher.start((), xp=1000), free_choice(ACROBAT_DEDICATION))
    assert acrobat_benefits(higher, p2).acrobatics is Proficiency.MASTER


def test_retraining_blocked_with_followups():
    engine = progression()
    p6 = reach_six(engine)
    approve = Mock(return_value=True)
    with pytest.raises(ValueError, match="cannot retrain a dedication"):
        engine.retrain(
            p6, Retraining(2, FREE_ARCHETYPE_SLOT, SYNTHETIC_DEDICATION.ref, "gm-approval"),
            verify_gm_authorization=approve,
        )
    approve.assert_not_called()
    p2 = engine.advance(engine.start((), xp=1000), free_choice(ACROBAT_DEDICATION))
    swapped = engine.retrain(
        p2, Retraining(2, FREE_ARCHETYPE_SLOT, SYNTHETIC_DEDICATION.ref, "gm-approval"),
        verify_gm_authorization=approve,
    )
    assert acrobat_benefits(engine, swapped).acrobatics is Proficiency.TRAINED


def test_real_check_uses_the_projected_rank():
    engine = progression()
    p2 = engine.advance(engine.start((), xp=1000), free_choice(ACROBAT_DEDICATION))
    facts = engine.effective_facts(p2)
    modifier = dict(facts.skills)["acrobatics"].bonus(p2.level) + dict(facts.attributes)[Attribute.DEXTERITY]
    receipt = resolve_with_draws(dc=20, base_modifier=modifier, draws=[12])
    assert (receipt.total, receipt.final_degree) == (20, "success")


def test_acrobat_benefits_are_scoped_to_the_relevant_action_and_timing():
    engine = progression()
    p6 = reach_six(engine)
    b = acrobat_benefits(engine, p6)
    p7 = engine.advance(p6, (Selection("skill", GRACEFUL_LEAPER.ref),))
    master = acrobat_benefits(engine, p7)
    assert b.tumble_ignores_occupied_difficult_terrain("critical_success")
    assert not b.tumble_ignores_occupied_difficult_terrain("success")
    assert b.grants_quick_squeeze and not b.squeezes_at_full_speed
    assert master.squeezes_at_full_speed
    assert b.contortionist_primes_off_guard(skill="acrobatics", degree="success")
    assert not b.contortionist_primes_off_guard(skill="athletics", degree="critical_success")
    assert not b.contortionist_primes_off_guard(skill="acrobatics", degree="failure")
    assert b.jump_skill() == "athletics"
    with pytest.raises(ValueError, match="Graceful Leaper"):
        b.jump_skill(choose_acrobatics=True)
    assert master.jump_skill(choose_acrobatics=True) == "acrobatics"
    reaction = dict(melee=True, aware=True, off_guard=False)
    assert b.dodge_away_ac_bonus(**reaction) == Modifier("Dodge Away", 1, "circumstance", "bonus")
    covering_bonus = Modifier("Cover", 2, "circumstance", "bonus")
    assert resolve_typed_modifiers(20, (covering_bonus, b.dodge_away_ac_bonus(**reaction))).total_modifier == 22
    for override in ({"melee": False}, {"aware": False}, {"off_guard": True}):
        facts = reaction | override
        assert b.dodge_away_ac_bonus(**facts) is None
        assert b.dodge_away_step_feet(**facts, attack_degree="failure") == 0
    assert b.dodge_away_step_feet(**reaction, attack_degree="failure") == 5
    assert master.dodge_away_step_feet(**reaction, attack_degree="critical_failure") == 10
    assert master.dodge_away_step_feet(**reaction, attack_degree="success") == 0
