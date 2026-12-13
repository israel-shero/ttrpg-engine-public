"""Opt-in Bastion Dedication and its Reactive Shield grant.

Adapted ORC Licensed Material; see THIRD_PARTY_NOTICES.md. The caller
provides reviewed Shield Block entitlement and the authoritative combat profile.
"""

from dataclasses import replace

from ttrpg_engine.characters import PLAYER_CORE
from ttrpg_engine.combat.actions.model import Fighter
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.pf2e.progression import (
    AnyOf, Feature, FeatureKind, HasFeature, HasTag, Progress, Progression,
)

SHIELD_BLOCK_ENTITLEMENT = "feat:shield-block"
REACTIVE_SHIELD_SOURCE = RuleRecord(
    rule_id="reactive-shield",
    edition=PLAYER_CORE.edition,
    version="player-core-first-printing",
    origin=RuleOrigin.EXTERNAL_REFERENCE,
    license="ORC for designated Licensed Material",
    source_url="https://2e.aonprd.com/Feats.aspx?ID=4772",
    source_locator="Pathfinder Player Core, first printing, p. 140: Reactive Shield",
)
BASTION_DEDICATION = Feature(
    RuleRecord(
        rule_id="bastion-dedication",
        edition=PLAYER_CORE.edition,
        version="player-core-2-first-printing-bastion-v1",
        origin=RuleOrigin.EXTERNAL_REFERENCE,
        license="ORC for designated Licensed Material",
        source_url="https://2e.aonprd.com/Feats.aspx?ID=6262",
        source_locator="Pathfinder Player Core 2, first printing, p. 187: Bastion Dedication",
    ),
    frozenset((FeatureKind.ARCHETYPE_FEAT, FeatureKind.CLASS_FEAT)),
    minimum_level=2,
    prerequisite=AnyOf((HasFeature("shield-block"), HasTag(SHIELD_BLOCK_ENTITLEMENT))),
    archetype_id="bastion",
    dedication=True,
)
BASTION_FEATURES = (BASTION_DEDICATION,)


def apply_bastion(engine: Progression, progress: Progress, profile: Fighter) -> Fighter:
    """Project the dedication's reaction grant into a trusted combatant profile.

    A separately granted Reactive Shield is kept. Shield Block, equipment and
    the decision to use a reaction still come from the table's reviewed data.
    """
    if BASTION_DEDICATION.ref not in engine.capabilities(progress):
        return profile
    if not profile.shield_block:
        raise ValueError("Bastion profile must already have Shield Block")
    return replace(profile, reactive_shield=True)
