"""PF2e Remaster character choices, first-level statistics, and resources.

Mechanics reference Paizo's Pathfinder Player Core (first printing, Fall 2024
errata), especially pp. 19–29 and 400–402. Free Archetype configuration refers
to Pathfinder GM Core, p. 84. No ancestry, background, class, or feat content
is bundled here. Callers supply reviewed option data.
"""

from dataclasses import dataclass, fields
from enum import IntEnum, StrEnum
from typing import TypeVar

from ttrpg_engine.rulesets.catalog import RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.catalog.pf2e import PF2E_REMASTER_CATALOG

PLAYER_CORE = PF2E_REMASTER_CATALOG.get(
    "pf2e-remaster", "player-core", "first-printing-fall-2024-errata"
)


class Attribute(StrEnum):
    STRENGTH = "strength"
    DEXTERITY = "dexterity"
    CONSTITUTION = "constitution"
    INTELLIGENCE = "intelligence"
    WISDOM = "wisdom"
    CHARISMA = "charisma"


class Proficiency(IntEnum):
    UNTRAINED = 0
    TRAINED = 2
    EXPERT = 4
    MASTER = 6
    LEGENDARY = 8

    def bonus(self, level: int) -> int:
        _integer(level, "level", minimum=1, maximum=20)
        return 0 if self is Proficiency.UNTRAINED else level + int(self)


def _integer(
    value: int, label: str, *, minimum: int, maximum: int | None = None
) -> None:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"invalid {label}: {value!r}")


T = TypeVar("T")


def _unique(values: tuple[T, ...], label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"duplicate {label}")


def _text(value: str, label: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"invalid {label}: {value!r}")


@dataclass(frozen=True, slots=True)
class Ancestry:
    option_id: str
    boosts: tuple[frozenset[Attribute], ...]
    flaws: tuple[Attribute, ...]
    hit_points: int | None
    land_speed: int | None
    senses: tuple[str, ...] | None
    languages: tuple[str, ...] | None

    def __post_init__(self) -> None:
        _text(self.option_id, "ancestry ID")
        _unique(self.flaws, "ancestry flaw")
        if any(not isinstance(attribute, Attribute) for attribute in self.flaws):
            raise ValueError("invalid ancestry flaw")
        if self.hit_points is not None:
            _integer(self.hit_points, "ancestry HP", minimum=1)
        if self.land_speed is not None:
            _integer(self.land_speed, "land speed", minimum=0)
        for values in (self.senses, self.languages):
            if values is not None:
                _unique(values, "ancestry sense or language")
                for value in values:
                    _text(value, "sense or language")


@dataclass(frozen=True, slots=True)
class Background:
    option_id: str
    restricted_boost: frozenset[Attribute]

    def __post_init__(self) -> None:
        _text(self.option_id, "background ID")


@dataclass(frozen=True, slots=True)
class DefenseRanks:
    fortitude: Proficiency | None
    reflex: Proficiency | None
    will: Proficiency | None
    perception: Proficiency | None

    def __post_init__(self) -> None:
        for field in fields(self):
            rank = getattr(self, field.name)
            if rank is not None and not isinstance(rank, Proficiency):
                raise ValueError(f"invalid {field.name} proficiency")


@dataclass(frozen=True, slots=True)
class CharacterClass:
    option_id: str
    key_attributes: frozenset[Attribute]
    hit_points_per_level: int | None
    defenses: DefenseRanks

    def __post_init__(self) -> None:
        _text(self.option_id, "class ID")
        if self.hit_points_per_level is not None:
            _integer(self.hit_points_per_level, "class HP per level", minimum=1)


@dataclass(frozen=True, slots=True)
class Skill:
    """An effective skill rank from reviewed ancestry, background and class choices."""

    skill_id: str
    attribute: Attribute
    rank: Proficiency | None

    def __post_init__(self) -> None:
        _text(self.skill_id, "skill ID")
        if not isinstance(self.attribute, Attribute):
            raise ValueError("invalid skill attribute")
        if self.rank is not None and not isinstance(self.rank, Proficiency):
            raise ValueError("invalid skill proficiency")


@dataclass(frozen=True, slots=True)
class Armor:
    """Effective armor for AC. An unarmored character supplies their unarmored rank."""

    rank: Proficiency | None
    item_bonus: int = 0
    dexterity_cap: int | None = None

    def __post_init__(self) -> None:
        if self.rank is not None and not isinstance(self.rank, Proficiency):
            raise ValueError("invalid armor proficiency")
        _integer(self.item_bonus, "armor item bonus", minimum=0)
        if self.dexterity_cap is not None:
            _integer(self.dexterity_cap, "armor Dexterity cap", minimum=0)


@dataclass(frozen=True, slots=True)
class Feat:
    """Conjunctive, structured prerequisites for the feat types covered here."""

    feat_id: str
    minimum_level: int = 1
    attribute_minimums: tuple[tuple[Attribute, int], ...] = ()
    skill_minimums: tuple[tuple[str, Proficiency], ...] = ()
    required_feats: tuple[str, ...] = ()
    repeatable: bool = False

    def __post_init__(self) -> None:
        _text(self.feat_id, "feat ID")
        _integer(self.minimum_level, "feat level", minimum=1, maximum=20)
        _unique(tuple(attribute for attribute, _ in self.attribute_minimums), "attribute prerequisite")
        _unique(tuple(skill for skill, _ in self.skill_minimums), "skill prerequisite")
        _unique(self.required_feats, "feat prerequisite")
        for attribute, minimum in self.attribute_minimums:
            if not isinstance(attribute, Attribute) or type(minimum) is not int:
                raise ValueError("invalid attribute prerequisite")
        for skill, minimum in self.skill_minimums:
            _text(skill, "skill prerequisite")
            if not isinstance(minimum, Proficiency):
                raise ValueError("invalid skill prerequisite rank")
        for feat in self.required_feats:
            _text(feat, "feat prerequisite")
        if self.feat_id in self.required_feats:
            raise ValueError("a feat cannot require itself")
        if type(self.repeatable) is not bool:
            raise ValueError("invalid feat repeatability")


@dataclass(frozen=True, slots=True)
class RulesConfig:
    free_archetype: bool = False
    house_rules: tuple[RuleRecord, ...] = ()

    def __post_init__(self) -> None:
        if type(self.free_archetype) is not bool:
            raise ValueError("invalid Free Archetype setting")
        _unique(tuple(rule.rule_id for rule in self.house_rules), "house rule")
        if any(
            rule.origin != RuleOrigin.HOUSE_RULE or rule.edition != PLAYER_CORE.edition
            for rule in self.house_rules
        ):
            raise ValueError("house rules must be PF2e Remaster house-rule records")
        if len({rule.campaign_id for rule in self.house_rules}) > 1:
            raise ValueError("house rules must belong to the same campaign")

    def has_free_archetype_slot(self, level: int) -> bool:
        """Whether standard Free Archetype grants a feat slot at this level."""
        _integer(level, "level", minimum=1, maximum=20)
        return self.free_archetype and level % 2 == 0


@dataclass(frozen=True, slots=True)
class CharacterChoices:
    """Selected build options. Feats are in the order in which they are acquired.

    Skill entries are complete for the skills this sheet uses. Missing skill
    entries, absent armor, and None ranks represent unresolved information.
    """

    level: int
    ancestry: Ancestry
    background: Background
    character_class: CharacterClass
    ancestry_boosts: tuple[Attribute, ...]
    background_boosts: tuple[Attribute, ...]
    class_boost: Attribute
    free_boosts: tuple[Attribute, ...]
    alternate_ancestry_boosts: bool = False
    skills: tuple[Skill, ...] = ()
    armor: Armor | None = None
    feats: tuple[Feat, ...] = ()

    def __post_init__(self) -> None:
        _integer(self.level, "level", minimum=1, maximum=20)
        if type(self.alternate_ancestry_boosts) is not bool:
            raise ValueError("invalid ancestry boost method")
        _unique(tuple(skill.skill_id for skill in self.skills), "skill selection")


@dataclass(frozen=True, slots=True)
class DerivedStatistics:
    attributes: tuple[tuple[Attribute, int], ...]
    skills: tuple[tuple[str, int | None], ...]
    fortitude: int | None
    reflex: int | None
    will: int | None
    perception: int | None
    armor_class: int | None
    max_hit_points: int | None
    land_speed: int | None
    senses: tuple[str, ...] | None
    languages: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class CurrentResources:
    """Explicit current HP. None means unknown and never implies full HP."""

    hit_points: int | None = None

    def __post_init__(self) -> None:
        if self.hit_points is not None:
            _integer(self.hit_points, "current HP", minimum=0)


@dataclass(frozen=True, slots=True, init=False)
class CharacterSheet:
    choices: CharacterChoices
    statistics: DerivedStatistics
    resources: CurrentResources
    rules: RulesConfig
    mechanics_source: RuleRecord

    def __init__(
        self,
        choices: CharacterChoices,
        resources: CurrentResources = CurrentResources(),
        rules: RulesConfig = RulesConfig(),
    ) -> None:
        statistics = derive_level_one(choices)
        if (
            resources.hit_points is not None
            and statistics.max_hit_points is not None
            and resources.hit_points > statistics.max_hit_points
        ):
            raise ValueError("current HP exceeds maximum HP")
        object.__setattr__(self, "choices", choices)
        object.__setattr__(self, "statistics", statistics)
        object.__setattr__(self, "resources", resources)
        object.__setattr__(self, "rules", rules)
        object.__setattr__(self, "mechanics_source", PLAYER_CORE)


_ALL_ATTRIBUTES = frozenset(Attribute)


def _apply_boosts(
    modifiers: dict[Attribute, int],
    chosen: tuple[Attribute, ...],
    slots: tuple[frozenset[Attribute], ...],
    stage: str,
) -> None:
    if len(chosen) != len(slots):
        raise ValueError(f"wrong number of {stage} boosts")
    _unique(chosen, f"{stage} boost")
    for attribute, allowed in zip(chosen, slots, strict=True):
        if not isinstance(attribute, Attribute) or attribute not in allowed:
            raise ValueError(f"invalid {stage} boost: {attribute!r}")
        modifiers[attribute] += 1


def _validate_feats(choices: CharacterChoices, attributes: dict[Attribute, int]) -> None:
    ranks = {skill.skill_id: skill.rank for skill in choices.skills}
    selected: dict[str, Feat] = {}
    for feat in choices.feats:
        previous = selected.get(feat.feat_id)
        if previous is not None and (previous != feat or not feat.repeatable):
            raise ValueError(f"duplicate feat selection: {feat.feat_id}")
        if (
            choices.level < feat.minimum_level
            or any(attributes[attribute] < minimum for attribute, minimum in feat.attribute_minimums)
            or any(
                (rank := ranks.get(skill)) is None or rank < minimum
                for skill, minimum in feat.skill_minimums
            )
            or any(required not in selected for required in feat.required_feats)
        ):
            raise ValueError(f"unmet or unknown prerequisite for feat: {feat.feat_id}")
        selected[feat.feat_id] = feat


def _modifier(
    attribute_modifier: int, rank: Proficiency | None, level: int
) -> int | None:
    return None if rank is None else attribute_modifier + rank.bonus(level)


def _armor_class(dexterity: int, armor: Armor | None, level: int) -> int | None:
    if armor is None or armor.rank is None:
        return None
    if armor.dexterity_cap is not None:
        dexterity = min(dexterity, armor.dexterity_cap)
    return 10 + dexterity + armor.rank.bonus(level) + armor.item_bonus


def derive_level_one(choices: CharacterChoices) -> DerivedStatistics:
    """Recompute first-level base values using the pinned Player Core rules.

    Advancement, feat slots and effects, and house-rule effects require their
    own resolution before supplying effective options to the character sheet.
    """
    if choices.level != 1:
        raise ValueError("character derivation currently supports level 1")
    ancestry = choices.ancestry
    character_class = choices.character_class
    attributes = dict.fromkeys(Attribute, 0)
    ancestry_slots = ancestry.boosts
    if choices.alternate_ancestry_boosts:
        ancestry_slots = (_ALL_ATTRIBUTES,) * 2
    else:
        for attribute in ancestry.flaws:
            attributes[attribute] -= 1
    _apply_boosts(attributes, choices.ancestry_boosts, ancestry_slots, "ancestry")
    _apply_boosts(
        attributes,
        choices.background_boosts,
        (choices.background.restricted_boost, _ALL_ATTRIBUTES),
        "background",
    )
    _apply_boosts(attributes, (choices.class_boost,), (character_class.key_attributes,), "class")
    _apply_boosts(attributes, choices.free_boosts, (_ALL_ATTRIBUTES,) * 4, "free")
    _validate_feats(choices, attributes)
    constitution = attributes[Attribute.CONSTITUTION]
    dexterity = attributes[Attribute.DEXTERITY]
    wisdom = attributes[Attribute.WISDOM]
    ranks = character_class.defenses
    maximum_hp = None
    if ancestry.hit_points is not None and character_class.hit_points_per_level is not None:
        maximum_hp = ancestry.hit_points + character_class.hit_points_per_level + constitution
    level = choices.level
    return DerivedStatistics(
        attributes=tuple(attributes.items()),
        skills=tuple(
            (skill.skill_id, _modifier(attributes[skill.attribute], skill.rank, level))
            for skill in choices.skills
        ),
        fortitude=_modifier(constitution, ranks.fortitude, level),
        reflex=_modifier(dexterity, ranks.reflex, level),
        will=_modifier(wisdom, ranks.will, level),
        perception=_modifier(wisdom, ranks.perception, level),
        armor_class=_armor_class(dexterity, choices.armor, level),
        max_hit_points=maximum_hp,
        land_speed=ancestry.land_speed,
        senses=ancestry.senses,
        languages=ancestry.languages,
    )
