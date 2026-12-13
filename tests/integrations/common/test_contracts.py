from dataclasses import replace
from datetime import UTC, datetime
import unittest

from ttrpg_engine.integrations.common.preview import PreviewStatus, TargetSnapshot, reconcile
from ttrpg_engine.integrations.common.records import (
    MAX_RECORD_BYTES,
    Capability,
    Edition,
    EditionMapping,
    EditionMismatch,
    ExternalId,
    Field,
    InvalidRecord,
    License,
    NormalizedRecord,
    Provenance,
    Provider,
    RawRecord,
    parse_json_object,
)

SOURCE = Edition("synthetic-game", "1")
TARGET = Edition("synthetic-game", "2")
PROVIDER = Provider(
    "synthetic", frozenset({Capability.FILE_IMPORT}), frozenset({EditionMapping(SOURCE, TARGET)})
)
PROVENANCE = Provenance(
    "2026-01", datetime(2026, 1, 1, tzinfo=UTC), License("synthetic", "Test authors"),
    "https://provider.example/export",
)
PAYLOAD = b'{"id":"hidden-id","label":"hidden-label","unrecognized":true}'


class SyntheticAdapter:
    def parse(self, payload: bytes) -> RawRecord:
        data = parse_json_object(payload)
        external_id = data.get("id")
        if not isinstance(external_id, str):
            raise InvalidRecord("character ID must be text")
        return RawRecord(ExternalId("synthetic", "character", external_id), SOURCE, PROVENANCE, payload)

    def normalize(self, raw: RawRecord, target: Edition) -> NormalizedRecord:
        data = parse_json_object(raw.payload)
        return NormalizedRecord(
            raw, target,
            {"display_name": Field.from_value(data.get("label"), "/label")},
            tuple(sorted(data.keys() - {"id", "label"})),
        )


class ProviderContractsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = SyntheticAdapter()
        self.raw = PROVIDER.parse_file(self.adapter, PAYLOAD)
        self.record = PROVIDER.normalize(self.adapter, self.raw, TARGET)
        self.snapshot = TargetSnapshot("hidden-target", TARGET, 3, {
            "display_name": Field.from_value("hidden-before", "/prior"),
            "remaining_hp": Field.from_value(10, "/current"),
        })

    def test_adapter_provenance_and_reconciliation(self) -> None:
        self.assertEqual(self.raw.payload, PAYLOAD)
        self.assertEqual(len(self.raw.content_hash), 64)
        self.assertEqual(self.record.raw.provenance.license.identifier, "synthetic")
        self.assertEqual(self.record.fields["display_name"].source_locator, "/label")
        self.assertEqual(self.record.unmapped, ("unrecognized",))
        preview = reconcile(self.record, self.snapshot, expected_revision=3)
        self.assertEqual(preview.status, PreviewStatus.REQUIRES_REVIEW)
        self.assertEqual(tuple(change.name for change in preview.changes), ("display_name",))
        self.assertEqual(preview.changes[0].before, self.snapshot.fields["display_name"])
        self.assertEqual(preview.changes[0].after.value_json, b'"hidden-label"')
        self.assertEqual(self.snapshot.fields["display_name"].value_json, b'"hidden-before"')
        self.assertEqual(preview.redacted(), {"status": "requires_review"})
        for sensitive in ("hidden-id", "hidden-label", "hidden-target", "hidden-before",
                          "display_name", "unrecognized", "provider.example"):
            self.assertNotIn(sensitive, repr(preview))
            self.assertNotIn(sensitive, repr(preview.redacted()))

    def test_duplicate_import_is_scoped_to_target_snapshot_and_payload(self) -> None:
        preview = reconcile(self.record, self.snapshot, expected_revision=3)
        self.assertEqual(reconcile(self.record, self.snapshot, expected_revision=3), preview)
        after = replace(self.snapshot, imports=frozenset({preview.identity}), revision=4)
        duplicate = reconcile(self.record, after, expected_revision=4)
        self.assertEqual(duplicate.status, PreviewStatus.DUPLICATE)
        self.assertFalse(duplicate.changes)
        changed = PROVIDER.parse_file(self.adapter, b'{"id":"hidden-id","label":"changed"}')
        fresh = reconcile(PROVIDER.normalize(self.adapter, changed, TARGET), after, expected_revision=4)
        self.assertEqual(fresh.status, PreviewStatus.READY)
        self.assertNotEqual(fresh.identity, duplicate.identity)

    def test_stale_revision_precedes_duplicate_detection(self) -> None:
        original = reconcile(self.record, self.snapshot, expected_revision=3)
        after = replace(self.snapshot, imports=frozenset({original.identity}), revision=4)
        conflict = reconcile(self.record, after, expected_revision=3)
        self.assertEqual(conflict.status, PreviewStatus.REVISION_CONFLICT)
        self.assertFalse(conflict.changes)
        with self.assertRaises(InvalidRecord):
            reconcile(self.record, after, expected_revision=-1)

    def test_edition_mismatch_and_unsupported_capability(self) -> None:
        with self.assertRaises(EditionMismatch):
            PROVIDER.normalize(self.adapter, self.raw, SOURCE)
        with self.assertRaises(EditionMismatch):
            reconcile(self.record, replace(self.snapshot, edition=SOURCE), expected_revision=3)
        with self.assertRaises(InvalidRecord):
            replace(PROVIDER, capabilities=frozenset()).parse_file(self.adapter, PAYLOAD)
        with self.assertRaises(InvalidRecord):
            replace(PROVIDER, name="another-provider").parse_file(self.adapter, PAYLOAD)

    def test_equal_nested_values_do_not_generate_a_change(self) -> None:
        previous = Field.from_value({"b": [1, True], "a": None}, "/old")
        current = Field.from_value({"a": None, "b": [1, True]}, "/new")
        normalized = replace(self.record, fields={"data": current}, unmapped=())
        snapshot = replace(self.snapshot, fields={"data": previous})
        preview = reconcile(normalized, snapshot, expected_revision=3)
        self.assertEqual(preview.status, PreviewStatus.READY)
        self.assertFalse(preview.changes)

    def test_malformed_and_oversize_records_have_safe_errors(self) -> None:
        for payload in (b"", b"\xff", b"[]", b'{"id": 2}', b'{"id":"first","id":"second"}',
                        b'{"id":"placeholder","number":NaN}',
                        b'{"id":"placeholder","number":1e400}', b" " * (MAX_RECORD_BYTES + 1)):
            with self.subTest(size=len(payload)), self.assertRaises(InvalidRecord) as caught:
                PROVIDER.parse_file(self.adapter, payload)
            self.assertNotIn("placeholder", str(caught.exception))
        for source_url in ("http://provider.example", "https://user@provider.example",
                           "https://provider.example?credential=hidden"):
            with self.subTest(source_url=source_url), self.assertRaises(InvalidRecord):
                replace(PROVENANCE, source_url=source_url)
