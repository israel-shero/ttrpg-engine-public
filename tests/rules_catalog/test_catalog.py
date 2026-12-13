from dataclasses import FrozenInstanceError, replace
import unittest

from ttrpg_engine.rulesets.catalog import RuleCatalog, RuleOrigin, RuleRecord
from ttrpg_engine.rulesets.catalog.pf2e import PF2E_REMASTER_CATALOG


class RuleCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.reference = RuleRecord(
            rule_id="sample-check",
            edition="sample-edition",
            version="v1",
            origin=RuleOrigin.EXTERNAL_REFERENCE,
            license="Synthetic reference only",
            source_url="https://rules.example.org/reference",
            source_locator="Section 1",
        )

    def test_duplicate_key_rejected_even_when_metadata_differs(self) -> None:
        for duplicate in (self.reference, replace(self.reference, source_locator="Section 2")):
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ValueError, "duplicate"):
                RuleCatalog([self.reference, duplicate])

    def test_exact_version_and_edition(self) -> None:
        revised = replace(self.reference, version="v2")
        new_edition = replace(self.reference, edition="sample-next-edition")
        catalog = RuleCatalog([self.reference, revised, new_edition])
        self.assertIs(catalog.get("sample-edition", "sample-check", "v1"), self.reference)
        self.assertIs(catalog.get("sample-edition", "sample-check", "v2"), revised)
        self.assertIs(catalog.get("sample-next-edition", "sample-check", "v1"), new_edition)
        with self.assertRaises(KeyError):
            catalog.get("sample-next-edition", "sample-check", "v2")

    def test_campaign_scope_and_original_records(self) -> None:
        original = RuleRecord(
            "sample-check", "sample-edition", "v1", RuleOrigin.PROJECT_ORIGINAL, "Original fixture"
        )
        house = replace(
            original, origin=RuleOrigin.HOUSE_RULE, campaign_id="sample-campaign"
        )
        other_house = replace(house, campaign_id="sample-next-campaign")
        catalog = RuleCatalog([original, house, other_house])
        key = ("sample-edition", "sample-check", "v1")
        self.assertIs(catalog.get(*key), original)
        self.assertIs(catalog.get(*key, campaign_id="sample-campaign"), house)
        self.assertIs(catalog.get(*key, campaign_id="sample-next-campaign"), other_house)
        with self.assertRaises(KeyError):
            catalog.get(*key, campaign_id="unknown-campaign")
        with self.assertRaises(KeyError):
            RuleCatalog([house]).get(*key)

    def test_fingerprint_is_stable_and_sensitive_to_metadata(self) -> None:
        digest = self.reference.metadata_sha256
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(digest, replace(self.reference).metadata_sha256)
        for changes in (
            {"version": "v2"},
            {"source_locator": "Section 2"},
            {"interpretation_note": "Clarification pending"},
        ):
            with self.subTest(changes=changes):
                revised = replace(self.reference, **changes)
                self.assertNotEqual(digest, revised.metadata_sha256)
        with self.assertRaises(FrozenInstanceError):
            setattr(self.reference, "version", "v2")

    def test_invalid_provenance(self) -> None:
        for changes in (
            {"origin": "external-reference"},
            {"rule_id": ""},
            {"edition": " sample-edition"},
            {"version": ""},
            {"license": ""},
            {"source_url": None},
            {"source_url": "http://rules.example.org/reference"},
            {"source_url": "https://"},
            {"source_url": "https://u:p@rules.example.org/"},
            {"source_url": "https://rules.example.org:99999/"},
            {"source_url": "https://rules.example.org/a b"},
            {"source_locator": None},
            {"source_locator": " "},
            {"interpretation_note": ""},
            {"campaign_id": "sample-campaign"},
            {"origin": RuleOrigin.HOUSE_RULE},
            {"origin": RuleOrigin.HOUSE_RULE, "campaign_id": ""},
            {"errata_url": "https://rules.example.org/errata"},
            {"errata_date": "2026-01-20"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.reference, **changes)

    def test_errata_precision_and_calendar_validation(self) -> None:
        for value in ("2024-02-29", "2024-fall"):
            with self.subTest(value=value):
                revised = replace(
                    self.reference,
                    errata_date=value,
                    errata_url="https://rules.example.org/errata",
                )
                self.assertEqual(revised.errata_date, value)
        for value in ("2025-02-29", "2024-2-9", "2024", "2024-late"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(
                    self.reference,
                    errata_date=value,
                    errata_url="https://rules.example.org/errata",
                )

    def test_pf2e_seed_pins_publisher_printing_and_errata(self) -> None:
        record = PF2E_REMASTER_CATALOG.get(
            "pf2e-remaster", "player-core", "first-printing-fall-2024-errata"
        )
        self.assertEqual(record.origin, RuleOrigin.EXTERNAL_REFERENCE)
        self.assertEqual(record.errata_date, "2024-fall")
        self.assertIsNone(record.campaign_id)
        with self.assertRaises(KeyError):
            PF2E_REMASTER_CATALOG.get("pf2e-remaster", "player-core", "latest")
