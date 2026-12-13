"""Read-only whole-book coverage for the public Player Core 2 workstream.

Discovery counts are not a rules catalog and never enable rules. The tested
pilots are reported by exact version from the modules that own their rules.
"""

from dataclasses import asdict, dataclass
import json

from ttrpg_engine.rulesets.catalog import RuleOrigin
from ttrpg_engine.rulesets.pf2e.progression import Feature
from ttrpg_engine.rulesets.pf2e.progression.acrobat import ACROBAT_FEATURES
from ttrpg_engine.rulesets.pf2e.progression.bastion import BASTION_FEATURES, REACTIVE_SHIELD_SOURCE

PUBLISHER_URL = "https://store.paizo.com/pathfinder-player-core-2/"
DISCOVERY_URL = "https://2e.aonprd.com/Sources.aspx?ID=227"
ERRATA_URL = "https://paizo.com/pathfinder/faq"
LICENSE_URL = "https://paizo.com/licenses"

# Counts observed in the source directory, not mutually exclusive totals.
DISCOVERY_COUNTS = (
    ("classes", 8),
    ("archetypes", 43),
    ("backgrounds", 24),
    ("feat_records", 1002),
    ("spells", 158),
    ("rituals", 13),
    ("equipment_records", 172),
    ("weapons", 16),
)


@dataclass(frozen=True, slots=True)
class Workstream:
    id: str
    topics: tuple[str, ...]
    status: str
    missing: str


WORKSTREAMS = (
    Workstream("ancestries-backgrounds", ("ancestries", "heritages", "backgrounds"),
               "indexed-not-automated",
               "Versioned build data and tests for choices, grants, and prerequisites."),
    Workstream("classes", (
        "alchemist", "barbarian", "champion", "investigator", "monk", "oracle",
        "sorcerer", "swashbuckler",
    ), "indexed-not-automated",
               "Class chassis, progression, and resource/action effects for each class."),
    Workstream("archetypes", ("multiclass-archetypes", "other-archetypes"),
               "two-partial-pilots",
               "Remaining feats, later build choices, and automated encounter timing."),
    Workstream("feats", ("ancestry", "class", "archetype", "skill", "general"),
               "archetype-pilot-only",
               "Per-feat prerequisite and effect review; do not infer coverage from tag data."),
    Workstream("spells-rituals", ("spells", "rituals"), "indexed-not-automated",
               "Review individual effects; the existing generic cast engine is not a book catalog."),
    Workstream("equipment-alchemy", ("equipment", "weapons", "alchemy"),
               "indexed-not-automated",
               "Review activations, item variants and timed resource consumption."),
)


@dataclass(frozen=True, slots=True)
class Pilot:
    id: str
    page: int
    features: tuple[Feature, ...]
    expected_rules: tuple[tuple[str, str, int], ...]
    supports: tuple[str, ...]
    limits: tuple[str, ...]
    tests: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.page) is not int or self.page < 1 or not self.features:
            raise ValueError("invalid Player Core 2 pilot")
        actual = tuple((f.ref.rule_id, f.ref.version) for f in self.features)
        expected = tuple((rule_id, version) for rule_id, version, _ in self.expected_rules)
        if actual != expected or len(set(actual)) != len(actual):
            raise ValueError(f"{self.id}: manifest no longer matches the reviewed rule versions")
        expected_locator = f"Pathfinder Player Core 2, first printing, p. {self.page}: "
        for feature, (_, _, reference_id) in zip(self.features, self.expected_rules, strict=True):
            source = feature.source
            if (
                source.origin is not RuleOrigin.EXTERNAL_REFERENCE
                or source.edition != "pf2e-remaster"
                or source.license != "ORC for designated Licensed Material"
                or not (source.source_locator or "").startswith(expected_locator)
                or source.source_url != f"https://2e.aonprd.com/Feats.aspx?ID={reference_id}"
            ):
                raise ValueError(f"{self.id}: not an exact Player Core 2 Remaster source")

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id, "page": self.page, "status": "partial",
            "reviewed_rules": [{
                "id": f.ref.rule_id,
                "version": f.ref.version,
                "source": f.source.source_url,
                "locator": f.source.source_locator,
            } for f in self.features],
            "supports": self.supports, "limits": self.limits, "test_paths": self.tests,
        }


PILOTS = (
    Pilot(
        "acrobat", 183, ACROBAT_FEATURES,
        (
            ("acrobat-dedication", "player-core-2-first-printing-acrobat-v1", 6240),
            ("acrobat-contortionist", "player-core-2-first-printing-acrobat-v1", 6241),
            ("acrobat-dodge-away", "player-core-2-first-printing-acrobat-v1", 6242),
            ("acrobat-graceful-leaper", "player-core-2-first-printing-acrobat-v1", 6243),
        ),
        ("feat selection and dedication lockout", "Acrobatics ranks and GM-facing benefits"),
        ("not a complete feat tree", "no automatic movement or reaction timing"),
        ("tests/pf2e/progression/test_acrobat.py",),
    ),
    Pilot(
        "bastion", 187, BASTION_FEATURES,
        (("bastion-dedication", "player-core-2-first-printing-bastion-v1", 6262),),
        ("dedication qualification", "Reactive Shield on a trusted melee Strike"),
        ("no later Bastion feats", "no player-facing reaction decision"),
        ("tests/pf2e/progression/test_bastion.py", "tests/combat/actions/test_reactive_shield.py"),
    ),
)


def coverage() -> dict[str, object]:
    """Return a deterministic snapshot without downloading or activating content."""
    reviewed = sum(len(p.features) for p in PILOTS)
    return {
        "schema_version": 1,
        "book_id": "pf2e-remaster-player-core-2",
        "title": "Pathfinder Player Core 2",
        "baseline": "Remaster first printing; apply errata per rule, not globally",
        "sources": {
            "publisher": PUBLISHER_URL, "discovery_index": DISCOVERY_URL,
            "errata": ERRATA_URL, "licensing": LICENSE_URL,
        },
        "discovery_counts": {
            "observed_on": "2026-12-13", "distinct_categories_may_overlap": True,
            "counts": dict(DISCOVERY_COUNTS),
        },
        "reviewed_pc2_feat_count": reviewed,
        "complete_pc2_classes": 0,
        "complete_pc2_archetypes": 0,
        "workstreams": [asdict(w) for w in WORKSTREAMS],
        "pilots": [p.to_dict() for p in PILOTS],
        "cross_book_dependencies": [{
            "used_by": "bastion", "id": REACTIVE_SHIELD_SOURCE.rule_id,
            "locator": REACTIVE_SHIELD_SOURCE.source_locator,
            "source": REACTIVE_SHIELD_SOURCE.source_url,
            "counts_as_player_core_2_feat": False,
        }],
        "exclusions": ("legacy and mixed-license records without review",
                       "book prose, settings, art, trademarks and campaign material"),
    }


if __name__ == "__main__":
    print(json.dumps(coverage(), indent=2, sort_keys=True, ensure_ascii=False))
