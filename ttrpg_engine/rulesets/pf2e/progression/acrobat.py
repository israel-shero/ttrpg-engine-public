"""Opt-in Acrobat build and table-facing benefits, Player Core 2 p. 183.

This module contains an adaptation of ORC Licensed Material; see
THIRD_PARTY_NOTICES.md. It does not fetch outside content at runtime.
"""

from dataclasses import dataclass
from typing import Literal

from ttrpg_engine.characters import PLAYER_CORE, Proficiency
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.pf2e.checks import DegreeOfSuccess, Modifier
from ttrpg_engine.rulesets.pf2e.progression import (
    AllOf,
    Feature,
    FeatureKind,
    HasFeature,
    Progress,
    Progression,
    SkillMinimum,
    SkillRankFloor,
)

_ACROBATICS = "acrobatics"
_VERSION = "player-core-2-first-printing-acrobat-v1"
_CLASS_ARCHETYPE = frozenset((FeatureKind.ARCHETYPE_FEAT, FeatureKind.CLASS_FEAT))


def _source(rule_id: str, nethys_id: int, name: str) -> RuleRecord:
    return RuleRecord(
        rule_id=rule_id,
        edition=PLAYER_CORE.edition,
        version=_VERSION,
        origin=RuleOrigin.EXTERNAL_REFERENCE,
        license="ORC for designated Licensed Material",
        source_url=f"https://2e.aonprd.com/Feats.aspx?ID={nethys_id}",
        source_locator=f"Pathfinder Player Core 2, first printing, p. 183: {name}",
    )


ACROBAT_DEDICATION = Feature(
    _source("acrobat-dedication", 6240, "Acrobat Dedication"),
    _CLASS_ARCHETYPE,
    minimum_level=2,
    prerequisite=SkillMinimum(_ACROBATICS, Proficiency.TRAINED),
    archetype_id="acrobat",
    dedication=True,
    skill_rank_floors=(
        SkillRankFloor(_ACROBATICS, 2, Proficiency.EXPERT),
        SkillRankFloor(_ACROBATICS, 7, Proficiency.MASTER),
        SkillRankFloor(_ACROBATICS, 15, Proficiency.LEGENDARY),
    ),
)
_DEDICATION = HasFeature(ACROBAT_DEDICATION.ref.rule_id)
CONTORTIONIST = Feature(
    _source("acrobat-contortionist", 6241, "Contortionist"),
    _CLASS_ARCHETYPE,
    minimum_level=4,
    prerequisite=_DEDICATION,
    archetype_id="acrobat",
)
DODGE_AWAY = Feature(
    _source("acrobat-dodge-away", 6242, "Dodge Away"),
    _CLASS_ARCHETYPE,
    minimum_level=6,
    prerequisite=_DEDICATION,
    archetype_id="acrobat",
)
GRACEFUL_LEAPER = Feature(
    _source("acrobat-graceful-leaper", 6243, "Graceful Leaper"),
    frozenset((FeatureKind.ARCHETYPE_FEAT, FeatureKind.SKILL_FEAT)),
    minimum_level=7,
    prerequisite=AllOf((_DEDICATION, SkillMinimum(_ACROBATICS, Proficiency.MASTER))),
    archetype_id="acrobat",
)
ACROBAT_FEATURES = (ACROBAT_DEDICATION, CONTORTIONIST, DODGE_AWAY, GRACEFUL_LEAPER)


@dataclass(frozen=True, slots=True)
class AcrobatBenefits:
    """Capabilities for a reviewed character; the GM still resolves the scene."""

    acrobatics: Proficiency | None
    dedication: bool
    contortionist: bool
    dodge_away: bool
    graceful_leaper: bool

    @property
    def grants_quick_squeeze(self) -> bool:
        """Report the derived Player Core feat without counting it twice."""
        return self.contortionist

    @property
    def squeezes_at_full_speed(self) -> bool:
        return self.contortionist and self._master_or_better

    @property
    def _master_or_better(self) -> bool:
        return self.acrobatics is not None and self.acrobatics >= Proficiency.MASTER

    def tumble_ignores_occupied_difficult_terrain(self, degree: DegreeOfSuccess) -> bool:
        """Only the enemy space on a critical success, not other terrain."""
        return self.dedication and degree == "critical_success"

    def contortionist_primes_off_guard(self, *, skill: str, degree: DegreeOfSuccess) -> bool:
        """Whether this Escape opens the next attack against that creature.

        The caller records the creature, spends the opening at most once,
        and expires it at the end of the escaping character's next turn.
        """
        return self.contortionist and skill == _ACROBATICS and degree in (
            "success", "critical_success",
        )

    def dodge_away_ac_bonus(self, *, melee: bool, aware: bool, off_guard: bool) -> Modifier | None:
        """Use before resolving the triggering attack, if the reaction is spent."""
        if self.dodge_away and melee is True and aware is True and off_guard is False:
            return Modifier("Dodge Away", 1, "circumstance", "bonus")
        return None

    def dodge_away_step_feet(
        self, *, melee: bool, aware: bool, off_guard: bool, attack_degree: DegreeOfSuccess,
    ) -> int:
        """Distance offered after a miss, if the same eligible reaction was spent."""
        if self.dodge_away_ac_bonus(melee=melee, aware=aware, off_guard=off_guard) is None:
            return 0
        return (10 if self._master_or_better else 5) if attack_degree in (
            "failure", "critical_failure",
        ) else 0

    def jump_skill(self, *, choose_acrobatics: bool = False) -> Literal["athletics", "acrobatics"]:
        """Select the check skill for a GM-authorized High or Long Jump."""
        if choose_acrobatics and not self.graceful_leaper:
            raise ValueError("Acrobatics for High or Long Jump requires Graceful Leaper")
        return "acrobatics" if choose_acrobatics else "athletics"


def acrobat_benefits(engine: Progression, progress: Progress) -> AcrobatBenefits:
    owned = set(engine.capabilities(progress))
    return AcrobatBenefits(
        acrobatics=dict(engine.effective_facts(progress).skills).get(_ACROBATICS),
        dedication=ACROBAT_DEDICATION.ref in owned,
        contortionist=CONTORTIONIST.ref in owned,
        dodge_away=DODGE_AWAY.ref in owned,
        graceful_leaper=GRACEFUL_LEAPER.ref in owned,
    )
