from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ttrpg_engine.continuity.archive import RecordKind, TranscriptArchive, TranscriptRecord
from ttrpg_engine.continuity.index import ArchiveRef, ContinuityIndex, EntryKind, IndexEntry, Knowledge
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.projections import ProjectionError, ViewAccess
from ttrpg_engine.time import Calendar, SECONDS_PER_DAY


class ContinuityIndexTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = TranscriptArchive(Path(directory.name) / "archive.db")
        self.gm = ViewAccess("campaign", Role.TRUSTED_GM)
        self.player = ViewAccess("campaign", Role.PLAYER)
        self.public = self.add_source("public")
        self.secret = self.add_source("secret", visibility=Visibility.SECRET)

    def add_source(self, turn_id, *, campaign="campaign", visibility=Visibility.PUBLIC):
        record = TranscriptRecord(
            campaign, "source-chat", turn_id, "internal-locator", visibility,
            RecordKind.VERBATIM, speaker="source-speaker", verbatim_text="raw narrative",
        )
        self.archive.append(ViewAccess(campaign, Role.TRUSTED_GM), record)
        return ArchiveRef.from_record(record)

    def entry(self, key, revision, kind, **changes):
        return replace(IndexEntry(
            campaign_id="campaign", key=key, revision=revision, kind=kind,
            summary=f"Summary {key} {revision}", knowledge=Knowledge.KNOWN,
            visibility=Visibility.PUBLIC, date=Calendar().at(0), entity_ids=("hero", "ally"),
            event_ids=(f"event-{revision}",), sources=(self.public,),
        ), **changes)

    def test_compact_preserves_current_state_and_provenance(self):
        rows = [
            self.entry("old-checkpoint", 1, EntryKind.CHECKPOINT),
            self.entry("new-checkpoint", 2, EntryKind.CHECKPOINT, rules_version="pf2e-remaster"),
            self.entry("supplies", 3, EntryKind.RESOURCE),
            self.entry("supplies", 4, EntryKind.RESOURCE, summary="Three rations"),
            self.entry("bridge", 4, EntryKind.QUESTION),
            self.entry("bridge", 5, EntryKind.QUESTION, active=False),
            self.entry("signal", 6, EntryKind.QUESTION),
            self.entry("guide", 7, EntryKind.COMMITMENT),
            self.entry("rumor", 8, EntryKind.FACT, knowledge=Knowledge.CLAIMED),
            self.entry("tracks", 9, EntryKind.FACT, knowledge=Knowledge.INFERRED),
            self.entry("ally", 10, EntryKind.RELATIONSHIP),
        ]
        index = ContinuityIndex(self.player, self.archive, rows)
        for format in ("json", "markdown"):
            packet = index.compact(max_bytes=10_000, format=format)
            other = ContinuityIndex(self.player, self.archive, reversed(rows))
            self.assertEqual(packet, other.compact(max_bytes=10_000, format=format))
            self.assertNotIn("old-checkpoint", packet.content)
            self.assertNotIn("bridge", packet.content)
            self.assertNotIn("Summary supplies 3", packet.content)
            self.assertNotIn("raw narrative", packet.content)
            self.assertNotIn("internal-locator", packet.content)
        wire = json.loads(index.compact(max_bytes=10_000).content)
        self.assertEqual(wire["checkpoint"]["key"], "new-checkpoint")
        self.assertEqual(wire["checkpoint"]["rules_version"], "pf2e-remaster")
        self.assertEqual([row["kind"] for row in wire["entries"]], [
            "resource", "question", "commitment", "fact", "fact", "relationship",
        ])
        self.assertEqual([row["knowledge"] for row in wire["entries"][3:5]], ["inferred", "claimed"])
        source_id, = wire["checkpoint"]["source_ids"]
        self.assertEqual(index.resolve_source(source_id).turn_id, "public")
        self.assertEqual(len(self.archive.records(self.gm)), 2)

    def test_secret_and_cross_campaign_data_have_no_player_footprint(self):
        foreign_source = self.add_source("public", campaign="other")
        base = self.entry("supplies", 1, EntryKind.RESOURCE)
        hidden = self.entry(
            "supplies", 2, EntryKind.RESOURCE, visibility=Visibility.SECRET, active=False,
        )
        mixed_sources = self.entry("mixed", 3, EntryKind.FACT, sources=(self.public, self.secret))
        foreign = self.entry("foreign", 5, EntryKind.FACT, campaign_id="other", sources=(foreign_source,))
        wrong_campaign_ref = self.entry("wrong-ref", 6, EntryKind.FACT, sources=(foreign_source,))
        malformed_source = ArchiveRef("campaign", "unavailable", "unknown", RecordKind.GAP)
        unresolved = self.entry("unresolved", 7, EntryKind.FACT, sources=(malformed_source,))
        rows = [base, hidden, mixed_sources, foreign, wrong_campaign_ref, unresolved]
        index = ContinuityIndex(self.player, self.archive, rows)
        expected = ContinuityIndex(self.player, self.archive, [base])
        for format in ("json", "markdown"):
            self.assertEqual(
                index.compact(max_bytes=10_000, format=format),
                expected.compact(max_bytes=10_000, format=format),
            )
            self.assertEqual(
                index.expand(max_bytes=10_000, format=format, entity_id="hero"),
                expected.expand(max_bytes=10_000, format=format, entity_id="hero"),
            )
        for ref in (self.secret, foreign_source, malformed_source):
            with self.assertRaises(ProjectionError):
                index.resolve_source(ref.source_id())
        gm = ContinuityIndex(self.gm, self.archive, rows)
        self.assertEqual(gm.resolve_source(self.secret.source_id()).turn_id, "secret")
        self.assertEqual(
            [row["key"] for row in json.loads(gm.compact(max_bytes=10_000).content)["entries"]],
            ["mixed"],
        )

    def test_expansion_matches_all_selectors_and_includes_history(self):
        tomorrow = Calendar().at(SECONDS_PER_DAY)
        rows = [
            self.entry("supplies", 1, EntryKind.RESOURCE),
            self.entry("supplies", 2, EntryKind.RESOURCE, date=tomorrow),
            self.entry("supplies", 3, EntryKind.RESOURCE, date=tomorrow, active=False),
        ]
        index = ContinuityIndex(self.player, self.archive, rows)

        def matches(**selectors):
            return json.loads(index.expand(max_bytes=10_000, **selectors).content)["entries"]

        self.assertEqual([row["active"] for row in matches(entity_id="hero", date=tomorrow)], [False, True])
        self.assertEqual([row["event_ids"] for row in matches(event_id="event-2")], [["event-2"]])
        self.assertEqual([row["event_ids"] for row in matches(entity_id="hero", offset=1)],
                         [["event-2"], ["event-1"]])
        self.assertEqual(matches(event_id="event-2", date=Calendar().at(0)), [])
        with self.assertRaises(ValueError):
            index.expand(max_bytes=10_000)
        with self.assertRaises(ValueError):
            index.expand(max_bytes=10_000, entity_id="hero", offset=-1)

    def test_budgets_count_utf8_and_preserve_whole_rows(self):
        checkpoint = self.entry("checkpoint", 1, EntryKind.CHECKPOINT)
        content = "🐉 雪\n<img src='https://example.test'> [link](https://example.test)"
        first = self.entry("first", 2, EntryKind.RESOURCE, summary=content)
        last = self.entry("last", 3, EntryKind.FACT)
        index = ContinuityIndex(self.player, self.archive, [checkpoint, first, last])
        for format in ("json", "markdown"):
            compact = ContinuityIndex(self.player, self.archive, [checkpoint, first])
            exact = compact.compact(max_bytes=10_000, format=format)
            packet = index.compact(max_bytes=exact.byte_count, format=format)
            self.assertEqual(packet.content, exact.content)
            self.assertEqual(packet.byte_count, len(packet.content.encode("utf-8")))
            self.assertEqual(packet.estimated_tokens, (packet.byte_count + 3) // 4)
            self.assertTrue(packet.truncated)
            self.assertFalse(exact.truncated)
            self.assertIn("雪", packet.content)
            with self.assertRaises(ValueError):
                index.compact(max_bytes=1, format=format)
        rendered = index.compact(max_bytes=10_000, format="markdown").content
        self.assertNotIn("<img", rendered)
        self.assertNotIn("https://", rendered)
        self.assertEqual(len(rendered.splitlines()), 4)
        with self.assertRaises(ValueError):
            index.compact(max_bytes=0)

    def test_conflicting_same_revision_fails_and_exact_retries_deduplicate(self):
        entry = self.entry("key", 1, EntryKind.FACT)
        index = ContinuityIndex(self.player, self.archive, [entry, entry])
        self.assertEqual(len(json.loads(index.compact(max_bytes=10_000).content)["entries"]), 1)
        with self.assertRaises(ValueError):
            ContinuityIndex(self.player, self.archive, [entry, replace(entry, summary="New")])
