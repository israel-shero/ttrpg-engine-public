"""PF2e Remaster feat and feature progression using reviewed build data."""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from ttrpg_engine.characters import PLAYER_CORE, Attribute, CharacterSheet, Proficiency, RulesConfig
from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord

LEVEL_XP = 1_000
MAX_LEVEL = 20
FREE_ARCHETYPE_SLOT = "free-archetype"
GM_CORE = RuleRecord(
    rule_id="free-archetype",
    edition=PLAYER_CORE.edition,
    version="first-printing",
    origin=RuleOrigin.EXTERNAL_REFERENCE,
    license="ORC for designated Licensed Material (reference metadata only)",
    source_url="https://store.paizo.com/pathfinder-gm-core/",
    source_locator="Pathfinder GM Core, first printing, p. 84",
)


class FeatureKind(StrEnum):
    ANCESTRY_FEAT = "ancestry-feat"
    CLASS_FEAT = "class-feat"
    GENERAL_FEAT = "general-feat"
    SKILL_FEAT = "skill-feat"
    ARCHETYPE_FEAT = "archetype-feat"
    CLASS_FEATURE = "class-feature"


@dataclass(frozen=True, slots=True)
class FeatureRef:
    rule_id: str
    version: str

    def __post_init__(self) -> None:
        if not all(_valid_id(value) for value in (self.rule_id, self.version)):
            raise ValueError("invalid feature reference")


@dataclass(frozen=True, slots=True)
class BuildFacts:
    """Reviewed facts at a specific acquisition level.

    Unknown attributes and skills are omitted or represented by None.
    Tags can identify a class, ancestry, access entitlement or other reviewed fact.
    """

    attributes: tuple[tuple[Attribute, int | None], ...] = ()
    skills: tuple[tuple[str, Proficiency | None], ...] = ()
    tags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _unique((attribute for attribute, _ in self.attributes), "attribute")
        _unique((skill for skill, _ in self.skills), "skill")
        if any(
            not isinstance(attribute, Attribute) or (value is not None and type(value) is not int)
            for attribute, value in self.attributes
        ):
            raise ValueError("invalid attribute fact")
        if any(
            not _valid_id(skill) or (rank is not None and not isinstance(rank, Proficiency))
            for skill, rank in self.skills
        ):
            raise ValueError("invalid skill fact")
        if any(not _valid_id(tag) for tag in self.tags):
            raise ValueError("invalid tag fact")

    @classmethod
    def from_sheet(cls, sheet: CharacterSheet, *, tags: frozenset[str] = frozenset()) -> "BuildFacts":
        choices = sheet.choices
        return cls(
            attributes=sheet.statistics.attributes,
            skills=tuple((skill.skill_id, skill.rank) for skill in choices.skills),
            tags=tags | {
                f"ancestry:{choices.ancestry.option_id}",
                f"background:{choices.background.option_id}",
                f"class:{choices.character_class.option_id}",
            },
        )


@dataclass(frozen=True, slots=True)
class AttributeMinimum:
    attribute: Attribute
    minimum: int

    def __post_init__(self) -> None:
        if not isinstance(self.attribute, Attribute) or type(self.minimum) is not int:
            raise ValueError("invalid attribute prerequisite")


@dataclass(frozen=True, slots=True)
class SkillMinimum:
    skill: str
    minimum: Proficiency

    def __post_init__(self) -> None:
        if not _valid_id(self.skill) or not isinstance(self.minimum, Proficiency):
            raise ValueError("invalid skill prerequisite")


@dataclass(frozen=True, slots=True)
class HasFeature:
    rule_id: str

    def __post_init__(self) -> None:
        if not _valid_id(self.rule_id):
            raise ValueError("invalid prerequisite feature ID")


@dataclass(frozen=True, slots=True)
class HasTag:
    tag: str

    def __post_init__(self) -> None:
        if not _valid_id(self.tag):
            raise ValueError("invalid prerequisite tag")


@dataclass(frozen=True, slots=True)
class AllOf:
    terms: tuple["Prerequisite", ...] = ()


@dataclass(frozen=True, slots=True)
class AnyOf:
    terms: tuple["Prerequisite", ...]

    def __post_init__(self) -> None:
        if not self.terms:
            raise ValueError("AnyOf requires at least one prerequisite")


Prerequisite = AttributeMinimum | SkillMinimum | HasFeature | HasTag | AllOf | AnyOf


def _satisfied(requirement: Prerequisite, facts: BuildFacts, owned: Collection[str]) -> bool:
    match requirement:
        case AttributeMinimum(attribute, minimum):
            value = dict(facts.attributes).get(attribute)
            return value is not None and value >= minimum
        case SkillMinimum(skill, minimum):
            rank = dict(facts.skills).get(skill)
            return rank is not None and rank >= minimum
        case HasFeature(rule_id):
            return rule_id in owned
        case HasTag(tag):
            return tag in facts.tags
        case AllOf(terms):
            return all(_satisfied(term, facts, owned) for term in terms)
        case AnyOf(terms):
            return any(_satisfied(term, facts, owned) for term in terms)


@dataclass(frozen=True, slots=True)
class SkillRankFloor:
    """A proficiency granted by an owned feature, not a stacking bonus."""

    skill: str
    minimum_level: int
    rank: Proficiency

    def __post_init__(self) -> None:
        _level(self.minimum_level)
        if (
            not _valid_id(self.skill)
            or not isinstance(self.rank, Proficiency)
            or self.rank is Proficiency.UNTRAINED
        ):
            raise ValueError("invalid skill rank floor")


@dataclass(frozen=True, slots=True)
class Feature:
    """Versioned catalog capability. Kinds can overlap for feats with multiple traits."""

    source: RuleRecord
    kinds: frozenset[FeatureKind]
    minimum_level: int = 1
    prerequisite: Prerequisite = AllOf()
    repeatable: bool = False
    archetype_id: str | None = None
    dedication: bool = False
    skill_rank_floors: tuple[SkillRankFloor, ...] = ()

    def __post_init__(self) -> None:
        _level(self.minimum_level)
        if not self.kinds or any(not isinstance(kind, FeatureKind) for kind in self.kinds):
            raise ValueError("invalid feature kinds")
        if FeatureKind.CLASS_FEATURE in self.kinds and len(self.kinds) != 1:
            raise ValueError("class features cannot also be feats")
        if self.source.edition != PLAYER_CORE.edition or type(self.repeatable) is not bool:
            raise ValueError("invalid feature edition or repeatability")
        if type(self.dedication) is not bool or (
            self.dedication and (self.archetype_id is None or self.repeatable)
        ):
            raise ValueError("invalid dedication metadata")
        if self.archetype_id is not None and (
            not _valid_id(self.archetype_id) or FeatureKind.ARCHETYPE_FEAT not in self.kinds
        ):
            raise ValueError("invalid archetype metadata")
        if any(not isinstance(floor, SkillRankFloor) for floor in self.skill_rank_floors):
            raise ValueError("invalid skill rank floor")
        _unique(((floor.skill, floor.minimum_level) for floor in self.skill_rank_floors),
                "skill rank floor")

    @property
    def ref(self) -> FeatureRef:
        return FeatureRef(self.source.rule_id, self.source.version)


@dataclass(frozen=True, slots=True)
class ChoiceSlot:
    slot_id: str
    kinds: frozenset[FeatureKind]
    retrainable: bool = True

    def __post_init__(self) -> None:
        if not _valid_id(self.slot_id) or type(self.retrainable) is not bool:
            raise ValueError("invalid choice slot")
        if not self.kinds or any(not isinstance(kind, FeatureKind) for kind in self.kinds):
            raise ValueError("invalid choice slot kinds")


@dataclass(frozen=True, slots=True)
class LevelPlan:
    """Reviewed advancement table entry and facts independent of retrainable choices."""

    facts: BuildFacts
    slots: tuple[ChoiceSlot, ...] = ()
    grants: tuple[FeatureRef, ...] = ()

    def __post_init__(self) -> None:
        _unique((slot.slot_id for slot in self.slots), "choice slot")
        if any(slot.slot_id == FREE_ARCHETYPE_SLOT for slot in self.slots):
            raise ValueError("reserved Free Archetype slot ID")


@dataclass(frozen=True, slots=True)
class Selection:
    slot_id: str
    feature: FeatureRef


@dataclass(frozen=True, slots=True)
class LevelChoices:
    level: int
    selections: tuple[Selection, ...]


@dataclass(frozen=True, slots=True)
class Progress:
    """Immutable level and XP projection with effective choices in acquisition order."""

    xp: int
    history: tuple[LevelChoices, ...]

    def __post_init__(self) -> None:
        if type(self.xp) is not int or self.xp < 0:
            raise ValueError("invalid XP")
        if not self.history or len(self.history) > MAX_LEVEL or any(
            type(entry.level) is not int or entry.level != expected
            for expected, entry in enumerate(self.history, 1)
        ):
            raise ValueError("progress requires consecutive levels starting at level 1")

    @property
    def level(self) -> int:
        return len(self.history)


@dataclass(frozen=True, slots=True)
class Retraining:
    acquisition_level: int
    slot_id: str
    replacement: FeatureRef
    authorization_id: str


@dataclass(frozen=True, slots=True)
class ChoiceOptions:
    legal: tuple[FeatureRef, ...]
    recommended: tuple[FeatureRef, ...]


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _unique(values: Iterable[str], label: str) -> None:
    items = tuple(values)
    if len(items) != len(set(items)):
        raise ValueError(f"duplicate {label}")


def _level(level: int) -> None:
    if type(level) is not int or not 1 <= level <= MAX_LEVEL:
        raise ValueError("invalid level")


_FREE_ARCHETYPE = ChoiceSlot(FREE_ARCHETYPE_SLOT, frozenset({FeatureKind.ARCHETYPE_FEAT}))


class Progression:
    """Trusted domain rules. Persist returned state and GM decisions at the service boundary."""

    def __init__(
        self,
        features: Iterable[Feature],
        plans: Mapping[int, LevelPlan],
        rules: RulesConfig = RulesConfig(),
    ) -> None:
        self._features: dict[FeatureRef, Feature] = {}
        for feature in features:
            if feature.ref in self._features:
                raise ValueError(f"duplicate feature version: {feature.ref}")
            if (
                feature.source.origin is RuleOrigin.HOUSE_RULE
                and feature.source not in rules.house_rules
            ):
                raise ValueError(f"unconfigured house rule: {feature.ref}")
            self._features[feature.ref] = feature
        self._plans = dict(plans)
        for level, plan in self._plans.items():
            _level(level)
            for grant in plan.grants:
                if self._feature(grant).kinds != {FeatureKind.CLASS_FEATURE}:
                    raise ValueError("fixed grants must be class features")
        self._rules = rules

    def slots(self, level: int) -> tuple[ChoiceSlot, ...]:
        plan = self._plan(level)
        if self._rules.has_free_archetype_slot(level):
            return (*plan.slots, _FREE_ARCHETYPE)
        return plan.slots

    def start(self, selections: tuple[Selection, ...], *, xp: int = 0) -> Progress:
        return self._validated(Progress(xp, (LevelChoices(1, selections),)))

    def award_xp(self, progress: Progress, amount: int) -> Progress:
        if type(amount) is not int or amount <= 0:
            raise ValueError("XP award must be a positive integer")
        return self._validated(replace(progress, xp=progress.xp + amount))

    def advance(self, progress: Progress, selections: tuple[Selection, ...]) -> Progress:
        if progress.level >= MAX_LEVEL:
            raise ValueError("maximum level reached")
        if progress.xp < LEVEL_XP:
            raise ValueError("insufficient XP to advance")
        entry = LevelChoices(progress.level + 1, selections)
        return self._validated(Progress(progress.xp - LEVEL_XP, (*progress.history, entry)))

    def options(
        self,
        progress: Progress,
        slot_id: str,
        *,
        prior_choices: tuple[Selection, ...] = (),
        recommendations: Iterable[FeatureRef] = (),
    ) -> ChoiceOptions:
        """List legal next-level candidates after validating the submitted partial choices."""
        owned = self._replay(progress.history)
        level = progress.level + 1
        self._apply_level(LevelChoices(level, prior_choices), owned, partial=True)
        slots = {slot.slot_id: slot for slot in self.slots(level)}
        if slot_id not in slots or any(choice.slot_id == slot_id for choice in prior_choices):
            raise ValueError(f"unavailable choice slot: {slot_id}")
        facts = self._facts_with_skill_floors(level, owned)
        archetypes = self._owned_archetypes(owned)
        legal = tuple(
            feature.ref
            for feature in self._features.values()
            if self._eligible(feature, level, facts, owned, archetypes, slots[slot_id])
        )
        recommended = tuple(dict.fromkeys(ref for ref in recommendations if ref in legal))
        return ChoiceOptions(legal, recommended)

    def retrain(
        self,
        progress: Progress,
        request: Retraining,
        *,
        verify_gm_authorization: Callable[[Progress, Retraining], bool],
    ) -> Progress:
        """Apply an explicitly authorized replacement and replay all acquisition levels.

        The trusted verifier binds the request and current state to an approved,
        completed downtime decision. This module has no authentication or clock.
        """
        _level(request.acquisition_level)
        if not _valid_id(request.authorization_id):
            raise ValueError("retraining requires GM authorization")
        if request.acquisition_level > progress.level:
            raise ValueError("unknown acquisition level")
        entry = progress.history[request.acquisition_level - 1]
        if not any(
            slot.slot_id == request.slot_id and slot.retrainable for slot in self.slots(entry.level)
        ):
            raise ValueError("slot cannot be retrained")
        original = next((s for s in entry.selections if s.slot_id == request.slot_id), None)
        if original is None or original.feature.rule_id == request.replacement.rule_id:
            raise ValueError("retraining requires a different selection")
        replaced = self._feature(original.feature)
        if replaced.dedication and replaced.archetype_id is not None:
            groups = self._owned_archetypes(self._replay(progress.history))
            if any(
                not feature.dedication
                for feature in groups.get(replaced.archetype_id, ())
            ):
                raise ValueError("cannot retrain a dedication while its archetype feats are owned")
        index = request.acquisition_level - 1
        selections = tuple(
            replace(selection, feature=request.replacement) if selection == original else selection
            for selection in entry.selections
        )
        history = (
            *progress.history[:index], replace(entry, selections=selections),
            *progress.history[index + 1:],
        )
        candidate = self._validated(replace(progress, history=history))
        if verify_gm_authorization(progress, request) is not True:
            raise ValueError("retraining requires GM authorization")
        return candidate

    def capabilities(self, progress: Progress) -> tuple[FeatureRef, ...]:
        """Return active grants and choices, including repeat selections."""
        return tuple(
            ref
            for refs in self._replay(progress.history).values()
            for ref in refs
        )

    def effective_facts(self, progress: Progress) -> BuildFacts:
        """Project reviewed build facts with the guaranteed ranks of acquired feats."""
        return self._facts_with_skill_floors(progress.level, self._replay(progress.history))

    def _facts_with_skill_floors(
        self, level: int, owned: Mapping[str, list[FeatureRef]],
    ) -> BuildFacts:
        facts = self._plan(level).facts
        skills = dict(facts.skills)
        for refs in owned.values():
            for floor in self._feature(refs[0]).skill_rank_floors:
                if floor.minimum_level <= level:
                    existing = skills.get(floor.skill)
                    if existing is None or floor.rank > existing:
                        skills[floor.skill] = floor.rank
        return facts if tuple(skills.items()) == facts.skills else replace(
            facts, skills=tuple(skills.items())
        )

    def _owned_archetypes(
        self, owned: Mapping[str, list[FeatureRef]],
    ) -> dict[str, list[Feature]]:
        groups: dict[str, list[Feature]] = {}
        for refs in owned.values():
            feature = self._feature(refs[0])
            if feature.archetype_id is not None:
                # Each rule ID contributes at most one distinct choice.
                groups.setdefault(feature.archetype_id, []).append(feature)
        return groups

    def _plan(self, level: int) -> LevelPlan:
        _level(level)
        if level not in self._plans:
            raise ValueError(f"missing advancement plan for level {level}")
        return self._plans[level]

    def _feature(self, ref: FeatureRef) -> Feature:
        if ref not in self._features:
            raise ValueError(f"unknown feature version: {ref}")
        return self._features[ref]

    def _validated(self, progress: Progress) -> Progress:
        self._replay(progress.history)
        return progress

    def _replay(self, history: tuple[LevelChoices, ...]) -> dict[str, list[FeatureRef]]:
        owned: dict[str, list[FeatureRef]] = {}
        for entry in history:
            self._apply_level(entry, owned)
        return owned

    def _apply_level(
        self,
        entry: LevelChoices,
        owned: dict[str, list[FeatureRef]],
        *,
        partial: bool = False,
    ) -> None:
        plan = self._plan(entry.level)
        slots = {slot.slot_id: slot for slot in self.slots(entry.level)}
        _unique((choice.slot_id for choice in entry.selections), "submitted choice slot")
        submitted = {choice.slot_id for choice in entry.selections}
        if not submitted <= slots.keys() or (not partial and submitted != slots.keys()):
            raise ValueError(f"wrong choice slots for level {entry.level}")
        for ref in plan.grants:
            self._acquire(ref, entry.level, owned)
        for choice in entry.selections:
            self._acquire(choice.feature, entry.level, owned, slots[choice.slot_id])

    def _acquire(
        self,
        ref: FeatureRef,
        level: int,
        owned: dict[str, list[FeatureRef]],
        slot: ChoiceSlot | None = None,
    ) -> None:
        feature = self._feature(ref)
        facts = self._facts_with_skill_floors(level, owned)
        archetypes = self._owned_archetypes(owned)
        if not self._eligible(feature, level, facts, owned, archetypes, slot):
            raise ValueError(f"ineligible feature {ref.rule_id!r} at level {level}")
        owned.setdefault(ref.rule_id, []).append(ref)

    @staticmethod
    def _eligible(
        feature: Feature,
        level: int,
        facts: BuildFacts,
        owned: dict[str, list[FeatureRef]],
        archetypes: Mapping[str, list[Feature]],
        slot: ChoiceSlot | None,
    ) -> bool:
        if feature.archetype_id is not None:
            if feature.dedication:
                if any(
                    any(choice.dedication for choice in group)
                    and (archetype_id == feature.archetype_id
                         or sum(not choice.dedication for choice in group) < 2)
                    for archetype_id, group in archetypes.items()
                ):
                    return False
            elif not any(choice.dedication for choice in archetypes.get(feature.archetype_id, ())):
                return False
        previous = owned.get(feature.ref.rule_id)
        return (
            feature.minimum_level <= level
            and (slot is None or bool(slot.kinds & feature.kinds))
            and (previous is None or (feature.repeatable and previous[0] == feature.ref))
            and _satisfied(feature.prerequisite, facts, owned)
        )
