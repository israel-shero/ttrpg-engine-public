import pytest

from ttrpg_engine.characters import PLAYER_CORE, RulesConfig
from ttrpg_engine.combat.actions import Defense, Fighter
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.pf2e.progression import (
    FREE_ARCHETYPE_SLOT, BuildFacts, ChoiceSlot, Feature, FeatureKind,
    LevelPlan, Progression, Selection,
)
from ttrpg_engine.rulesets.pf2e.progression.bastion import (
    BASTION_DEDICATION, BASTION_FEATURES, REACTIVE_SHIELD_SOURCE,
    SHIELD_BLOCK_ENTITLEMENT, apply_bastion,
)


def test_bastion_requires_an_owned_or_independently_reviewed_shield_block_feat():
    checkout = Selection(FREE_ARCHETYPE_SLOT, BASTION_DEDICATION.ref)
    missing = Progression(BASTION_FEATURES, {
        1: LevelPlan(BuildFacts()), 2: LevelPlan(BuildFacts()),
    }, RulesConfig(free_archetype=True))
    p = missing.start((), xp=1000)
    assert missing.options(p, FREE_ARCHETYPE_SLOT).legal == ()
    with pytest.raises(ValueError, match="ineligible feature"):
        missing.advance(p, (checkout,))
    granted = Progression(BASTION_FEATURES, {
        1: LevelPlan(BuildFacts()),
        2: LevelPlan(BuildFacts(tags=frozenset({SHIELD_BLOCK_ENTITLEMENT}))),
    }, RulesConfig(free_archetype=True))
    profile = Fighter(20, Defense(16), shield_block=True)
    p1 = granted.start((), xp=1000)
    assert apply_bastion(granted, p1, profile) is profile and not profile.reactive_shield
    p2 = granted.advance(p1, (checkout,))
    assert apply_bastion(granted, p2, profile).reactive_shield
    assert not profile.reactive_shield
    with pytest.raises(ValueError, match="already have Shield Block"):
        apply_bastion(granted, p2, Fighter(20, Defense(16)))


def test_bastion_works_in_a_normal_class_feat_slot():
    general = frozenset({FeatureKind.GENERAL_FEAT})
    shield_block = Feature(
        RuleRecord("shield-block", PLAYER_CORE.edition, "reviewed-1", RuleOrigin.EXTERNAL_REFERENCE,
                   "ORC for designated Licensed Material", source_url="https://2e.aonprd.com/Feats.aspx?ID=5212",
                   source_locator="Pathfinder Player Core, first printing, p. 262: Shield Block"),
        general,
    )
    engine = Progression((*BASTION_FEATURES, shield_block), {
        1: LevelPlan(BuildFacts(), (ChoiceSlot("general", general),)),
        2: LevelPlan(BuildFacts(), (ChoiceSlot("class", frozenset({FeatureKind.CLASS_FEAT})),)),
    })
    p1 = engine.start((Selection("general", shield_block.ref),), xp=1000)
    assert engine.options(p1, "class").legal == (BASTION_DEDICATION.ref,)
    p2 = engine.advance(p1, (Selection("class", BASTION_DEDICATION.ref),))
    assert set(engine.capabilities(p2)) == {shield_block.ref, BASTION_DEDICATION.ref}
    assert apply_bastion(engine, p2, Fighter(20, Defense(16), shield_block=True)).reactive_shield
    assert BASTION_DEDICATION.source.source_url.endswith("ID=6262")
    assert REACTIVE_SHIELD_SOURCE.source_url.endswith("ID=4772")
