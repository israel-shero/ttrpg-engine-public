"""Tests for Pathbuilder 2e import adapter (PB-01)."""

from __future__ import annotations

import json
import unittest
import zlib

from ttrpg_engine.integrations.common.records import (
    Capability,
    Edition,
    EditionMapping,
    EditionMismatch,
    InvalidRecord,
    License,
    Provenance,
    Provider,
    RawRecord,
)
from ttrpg_engine.integrations.pathbuilder import (
    PBEX_MAGIC,
    PBEX_VERSION,
    PATHBUILDER_PROVIDER,
    PathbuilderEditionMapper,
    PathbuilderFileParser,
    PathbuilderJSONParser,
    PathbuilderPBEXParser,
)


TEST_PROVENANCE = Provenance(
    "2026-01", __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("datetime").UTC),
    License("pathbuilder", "Pathbuilder 2e"), "https://pathbuilder2e.com"
)
SOURCE_EDITION = Edition("pathfinder2e", "player-core")
TARGET_EDITION = Edition("pf2e-remaster", "player-core")

# Minimal Pathbuilder JSON export
MINIMAL_JSON = {
    "build": {
        "id": "test-character-123",
        "name": "Test Hero",
        "level": 1,
        "class": "Fighter",
        "ancestry": "Human",
        "background": "Warrior",
        "alignment": "LG",
        "deity": "Iomedae",
        "size": "Medium",
        "gender": "Male",
        "age": "25",
        "abilities": {
            "strength": 18,
            "dexterity": 14,
            "constitution": 14,
            "intelligence": 10,
            "wisdom": 12,
            "charisma": 10,
        },
        "skills": {
            "athletics": {"rank": "trained"},
            "acrobatics": {"rank": "expert"},
        },
        "feats": [
            {"id": "sudden-charge", "name": "Sudden Charge"},
            {"id": "power-attack", "name": "Power Attack"},
        ],
        "spells": {},
        "inventory": [
            {"id": "longsword", "name": "Longsword"},
            {"id": "chain-mail", "name": "Chain Mail"},
        ],
        "languages": ["Common", "Dwarven"],
        "senses": ["Low-Light Vision"],
        "speed": {"land": 25},
        "ac": {"value": 16},
        "saves": {
            "fortitude": {"rank": "expert"},
            "reflex": {"rank": "trained"},
            "will": {"rank": "trained"},
        },
        "hp": {"max": 18, "current": 18},
        "resources": {"hero_points": 1},
        "notes": "Test character for PB-01",
    }
}


def make_pbex(payload: bytes) -> bytes:
    """Create a PBEX payload from JSON bytes."""
    compressed = zlib.compress(payload)
    size = len(payload).to_bytes(4, "little")
    return PBEX_MAGIC + bytes([PBEX_VERSION]) + size + compressed


class TestPathbuilderJSONParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = PathbuilderJSONParser(SOURCE_EDITION, TEST_PROVENANCE)

    def test_parse_valid_json(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        self.assertIsInstance(raw, RawRecord)
        self.assertEqual(raw.external_id.provider, "pathbuilder")
        self.assertEqual(raw.external_id.namespace, "character")
        self.assertEqual(raw.external_id.value, "test-character-123")
        self.assertEqual(raw.edition, SOURCE_EDITION)
        self.assertEqual(raw.payload, payload)

    def test_parse_missing_id(self) -> None:
        bad = {"build": {"name": "No ID"}}
        payload = json.dumps(bad).encode()
        with self.assertRaises(InvalidRecord):
            self.parser.parse(payload)

    def test_parse_empty_payload(self) -> None:
        with self.assertRaises(InvalidRecord):
            self.parser.parse(b"")


class TestPathbuilderPBEXParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = PathbuilderPBEXParser(SOURCE_EDITION, TEST_PROVENANCE)

    def test_parse_valid_pbex(self) -> None:
        json_payload = json.dumps(MINIMAL_JSON).encode()
        pbex_payload = make_pbex(json_payload)
        raw = self.parser.parse(pbex_payload)
        self.assertIsInstance(raw, RawRecord)
        self.assertEqual(raw.external_id.value, "test-character-123")

    def test_parse_invalid_magic(self) -> None:
        bad = b"XXXX" + b"\x01" + b"\x00\x00\x00\x00" + zlib.compress(b"{}")
        with self.assertRaises(InvalidRecord):
            self.parser.parse(bad)

    def test_parse_invalid_version(self) -> None:
        json_payload = json.dumps(MINIMAL_JSON).encode()
        compressed = zlib.compress(json_payload)
        size = len(json_payload).to_bytes(4, "little")
        bad = PBEX_MAGIC + b"\x02" + size + compressed
        with self.assertRaises(InvalidRecord):
            self.parser.parse(bad)

    def test_parse_corrupted_compression(self) -> None:
        bad = PBEX_MAGIC + bytes([PBEX_VERSION]) + b"\x00\x00\x00\x00" + b"not compressed"
        with self.assertRaises(InvalidRecord):
            self.parser.parse(bad)

    def test_parse_size_mismatch(self) -> None:
        json_payload = json.dumps(MINIMAL_JSON).encode()
        compressed = zlib.compress(json_payload)
        size = (len(json_payload) + 100).to_bytes(4, "little")
        bad = PBEX_MAGIC + bytes([PBEX_VERSION]) + size + compressed
        with self.assertRaises(InvalidRecord):
            self.parser.parse(bad)


class TestPathbuilderFileParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)

    def test_auto_detect_json(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        self.assertEqual(raw.external_id.value, "test-character-123")

    def test_auto_detect_pbex(self) -> None:
        json_payload = json.dumps(MINIMAL_JSON).encode()
        pbex_payload = make_pbex(json_payload)
        raw = self.parser.parse(pbex_payload)
        self.assertEqual(raw.external_id.value, "test-character-123")


class TestPathbuilderEditionMapper(unittest.TestCase):
    def setUp(self) -> None:
        self.mapper = PathbuilderEditionMapper({})
        self.parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)

    def test_normalize_json(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        record = self.mapper.normalize(raw, TARGET_EDITION)
        self.assertEqual(record.edition, TARGET_EDITION)
        self.assertIn("character_id", record.fields)
        self.assertEqual(json.loads(record.fields["character_id"].value_json), "test-character-123")
        self.assertIn("name", record.fields)
        self.assertIn("level", record.fields)
        self.assertIn("class", record.fields)
        self.assertIn("ancestry", record.fields)
        self.assertIn("background", record.fields)
        self.assertIn("ability.strength", record.fields)
        self.assertIn("skill.athletics.rank", record.fields)
        self.assertIn("skill.acrobatics.rank", record.fields)
        self.assertIn("feat_count", record.fields)
        self.assertEqual(json.loads(record.fields["feat_count"].value_json), 2)
        self.assertIn("item_count", record.fields)
        self.assertEqual(json.loads(record.fields["item_count"].value_json), 2)
        self.assertIn("languages", record.fields)
        self.assertIn("senses", record.fields)
        self.assertIn("speed.land", record.fields)
        self.assertIn("ac", record.fields)
        self.assertIn("save.fortitude.rank", record.fields)
        self.assertIn("hp", record.fields)
        self.assertIn("resources", record.fields)
        self.assertIn("notes", record.fields)

    def test_normalize_wrong_target_edition(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        with self.assertRaises(EditionMismatch):
            self.mapper.normalize(raw, SOURCE_EDITION)

    def test_normalize_pbex(self) -> None:
        json_payload = json.dumps(MINIMAL_JSON).encode()
        pbex_payload = make_pbex(json_payload)
        raw = self.parser.parse(pbex_payload)
        record = self.mapper.normalize(raw, TARGET_EDITION)
        self.assertEqual(record.edition, TARGET_EDITION)
        self.assertIn("character_id", record.fields)

    def test_unmapped_fields_reported(self) -> None:
        """Fields not explicitly handled should be reported as unmapped."""
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        record = self.mapper.normalize(raw, TARGET_EDITION)
        # The mapper extracts known fields; truly unknown fields would be unmapped
        # For this test data, all fields are recognized so unmapped should be empty
        self.assertEqual(record.unmapped, ())

    def test_to_character_choices(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        record = self.mapper.normalize(raw, TARGET_EDITION)
        choices = self.mapper.to_character_choices(record)
        self.assertEqual(choices.level, 1)
        self.assertEqual(choices.ancestry.option_id, "human")
        self.assertEqual(choices.background.option_id, "warrior")
        self.assertEqual(choices.character_class.option_id, "fighter")

    def test_to_inventory(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        record = self.mapper.normalize(raw, TARGET_EDITION)
        inventory = self.mapper.to_inventory(record, "test-owner")
        self.assertEqual(len(inventory.items), 2)
        self.assertEqual(inventory.items[0].item_id, "longsword")
        self.assertEqual(inventory.items[1].item_id, "chain-mail")

    def test_to_casting_state(self) -> None:
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = self.parser.parse(payload)
        record = self.mapper.normalize(raw, TARGET_EDITION)
        state = self.mapper.to_casting_state(record)
        # Fighter is not a caster, defaults to spontaneous
        self.assertEqual(state.tradition, "arcane")
        self.assertEqual(state.mode, "spontaneous")
        self.assertEqual(state.level, 1)


class TestPathbuilderProvider(unittest.TestCase):
    def test_provider_definition(self) -> None:
        self.assertEqual(PATHBUILDER_PROVIDER.name, "pathbuilder")
        self.assertIn(Capability.FILE_IMPORT, PATHBUILDER_PROVIDER.capabilities)
        self.assertEqual(len(PATHBUILDER_PROVIDER.edition_mappings), 1)

    def test_parse_file_json(self) -> None:
        parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = PATHBUILDER_PROVIDER.parse_file(parser, payload)
        self.assertEqual(raw.external_id.provider, "pathbuilder")
        self.assertEqual(raw.payload, payload)

    def test_parse_file_pbex(self) -> None:
        parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)
        json_payload = json.dumps(MINIMAL_JSON).encode()
        pbex_payload = make_pbex(json_payload)
        raw = PATHBUILDER_PROVIDER.parse_file(parser, pbex_payload)
        self.assertEqual(raw.external_id.provider, "pathbuilder")
        self.assertEqual(raw.payload, pbex_payload)  # PBEX parser preserves original payload

    def test_normalize_roundtrip(self) -> None:
        parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = PATHBUILDER_PROVIDER.parse_file(parser, payload)
        mapper = PathbuilderEditionMapper({})
        record = PATHBUILDER_PROVIDER.normalize(mapper, raw, TARGET_EDITION)
        self.assertEqual(record.edition, TARGET_EDITION)
        self.assertEqual(record.raw, raw)

    def test_rejects_different_provider(self) -> None:
        parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)
        payload = json.dumps(MINIMAL_JSON).encode()
        bad_provider = Provider("other", frozenset({Capability.FILE_IMPORT}), frozenset({EditionMapping(SOURCE_EDITION, TARGET_EDITION)}))
        with self.assertRaises(InvalidRecord):
            bad_provider.parse_file(parser, payload)

    def test_rejects_wrong_edition_mapping(self) -> None:
        parser = PathbuilderFileParser(SOURCE_EDITION, TEST_PROVENANCE)
        payload = json.dumps(MINIMAL_JSON).encode()
        raw = PATHBUILDER_PROVIDER.parse_file(parser, payload)
        mapper = PathbuilderEditionMapper({})
        with self.assertRaises(EditionMismatch):
            PATHBUILDER_PROVIDER.normalize(mapper, raw, SOURCE_EDITION)


if __name__ == "__main__":
    unittest.main()