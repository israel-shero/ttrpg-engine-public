"""Synthetic native web party backups for PB-02."""

import json
import unittest

from tests.integrations.pathbuilder.test_pathbuilder import SOURCE_EDITION, TARGET_EDITION, TEST_PROVENANCE
from ttrpg_engine.integrations.common.records import MAX_RECORD_BYTES, InvalidRecord
from ttrpg_engine.integrations.pathbuilder import PathbuilderEditionMapper, PathbuilderPartyBackupParser


def party():
    ids = ("save-c", "save-a", "save-b")
    return {
        "saveIDs": [json.dumps({"webID": key, "characterName": "Practice Hero"}) for key in ids],
        "saves": {
            key: json.dumps({
                "webID": key,
                "characterName": "Practice Hero",
                "hashMapPlayerSpells": {"synthetic-caster": {"1": [f"selected-{key}"]}},
                "unrecognizedField": {"keep": [1, None, False]},
            }, indent=2) for key in reversed(ids)
        },
        "portraits": {},
        "unknownBackupMetadata": "preserved",
    }


class PartyBackupTests(unittest.TestCase):
    def setUp(self):
        self.parser = PathbuilderPartyBackupParser(SOURCE_EDITION, TEST_PROVENANCE)

    def test_preserves_order_original_bytes_selected_fields_and_provenance(self):
        data = party()
        payload = json.dumps(data, indent=2).encode() + b"\n"
        backup = self.parser.parse(payload)
        self.assertEqual(backup.payload, payload)
        self.assertEqual(backup.edition, SOURCE_EDITION)
        self.assertEqual(backup.provenance, TEST_PROVENANCE)
        self.assertEqual([record.external_id.value for record in backup.records], ["save-c", "save-a", "save-b"])
        for record in backup.records:
            key = record.external_id.value
            self.assertEqual(record.payload, data["saves"][key].encode())
            self.assertEqual(record.provenance, TEST_PROVENANCE)
            self.assertEqual(json.loads(record.payload)["hashMapPlayerSpells"],
                             {"synthetic-caster": {"1": [f"selected-{key}"]}})

        data["saveIDs"].reverse()
        reordered = self.parser.parse(json.dumps(data).encode())
        self.assertEqual(reordered.records, tuple(reversed(backup.records)))

    def test_rejects_corrupt_or_inconsistent_records(self):
        cases = [
            {"saveIDs": ["not JSON"]},
            {"saveIDs": [json.dumps({"webID": "save-c"})] * 3},
            {"saveIDs": [json.dumps({"webID": "absent"})]},
            {"saveIDs": []},
            {"saveIDs": [json.dumps({"webID": " "})]},
            {"saves": {"save-c": "[]"}},
            {"saves": {"save-c": "\ud800"}},
            {"saves": {"save-c": {"webID": "save-c"}}},
            {"saves": {"save-c": json.dumps({"webID": "wrong"})}},
        ]
        for index, override in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(InvalidRecord):
                self.parser.parse(json.dumps(party() | override).encode())

    def test_bounds_and_requires_backup_shape(self):
        for payload in (b" " * (MAX_RECORD_BYTES + 1), b"{}", b"[]",
                        b'{"saves":{},"saves":{},"saveIDs":[]}'):
            with self.assertRaises(InvalidRecord):
                self.parser.parse(payload)
        empty = self.parser.parse(b'{"saves":{},"saveIDs":[]}')
        self.assertEqual(empty.records, ())

    def test_web_fields_require_mapping_before_character_normalization(self):
        backup = self.parser.parse(json.dumps(party()).encode())
        with self.assertRaisesRegex(InvalidRecord, "require build mapping"):
            PathbuilderEditionMapper({}).normalize(backup.records[0], TARGET_EDITION)
