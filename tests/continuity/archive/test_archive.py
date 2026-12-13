from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from ttrpg_engine.continuity.archive import (
    ArchiveConflict,
    ArchiveStorageError,
    AttachmentRef,
    RecordKind,
    TranscriptArchive,
    TranscriptRecord,
)
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.projections import ProjectionError, ViewAccess


class TranscriptArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name, "transcript.sqlite3")
        self.archive = TranscriptArchive(self.path)
        self.gm = ViewAccess("synthetic-campaign", Role.TRUSTED_GM)
        self.player = ViewAccess(self.gm.campaign_id, Role.PLAYER)
        self.record = TranscriptRecord(
            campaign_id=self.gm.campaign_id,
            chat_id="example/chat",
            turn_id="turn-001",
            source_locator="example/chat#turn-001",
            visibility=Visibility.PUBLIC,
            kind=RecordKind.VERBATIM,
            chat_title="Synthetic 🧭",
            speaker="Synthetic player",
            source_timestamp="2026-02-03T05:06:07.100+02:00",
            verbatim_text="  Cafe\u0301\r\n\t雪 🧭\x00\n  ",
        )

    def test_utf8_round_trip_and_attachment_digest_after_reopen(self) -> None:
        data = b"\x00\x90sample map\xff"
        ref = AttachmentRef.from_bytes("map 🧭.png", "example/map", data)
        self.assertEqual(ref.sha256_hex, sha256(data).hexdigest())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        record = replace(self.record, attachments=(ref,))
        self.assertTrue(self.archive.append(self.gm, record))
        recovered, = TranscriptArchive(self.path).records(self.player)
        self.assertEqual(recovered, record)
        assert recovered.verbatim_text is not None
        assert record.verbatim_text is not None
        self.assertEqual(recovered.verbatim_text.encode("utf-8"), record.verbatim_text.encode("utf-8"))

    def test_retries_idempotent_and_conflicts_preserve_existing_entry(self) -> None:
        self.assertTrue(self.archive.append(self.gm, self.record))
        self.assertFalse(TranscriptArchive(self.path).append(self.gm, replace(self.record)))
        for changed in (
            replace(self.record, verbatim_text="edited"),
            replace(self.record, visibility=Visibility.SECRET),
            replace(self.record, source_locator="different-source"),
        ):
            with self.subTest(changed=changed), self.assertRaises(ArchiveConflict):
                self.archive.append(self.gm, changed)
        self.assertEqual(self.archive.records(self.gm), (self.record,))

    def test_concurrent_retries_append_once(self) -> None:
        barrier = Barrier(2)

        def append() -> bool:
            archive = TranscriptArchive(self.path)
            barrier.wait(timeout=5)
            return archive.append(self.gm, self.record)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(append) for _ in range(2)]
            self.assertCountEqual([attempt.result(timeout=10) for attempt in attempts], [True, False])
        self.assertEqual(self.archive.records(self.gm), (self.record,))

    def test_visibility_and_campaign_scope_cover_all_metadata(self) -> None:
        hidden = replace(
            self.record,
            turn_id="turn-secret",
            visibility=Visibility.SECRET,
            chat_title="Synthetic secret title",
            source_locator="example/private",
            attachments=(AttachmentRef.from_bytes("secret.png", "example/hidden", b"synthetic"),),
        )
        other_gm = ViewAccess("other-campaign", Role.TRUSTED_GM)
        other = replace(self.record, campaign_id=other_gm.campaign_id)
        for record, access in ((hidden, self.gm), (other, other_gm), (self.record, self.gm)):
            self.archive.append(access, record)
        self.assertEqual(self.archive.records(self.player), (self.record,))
        self.assertEqual(self.archive.records(self.gm), (hidden, self.record))
        self.assertEqual(self.archive.records(other_gm), (other,))
        for access in (self.player, other_gm):
            with self.assertRaises(ProjectionError):
                self.archive.append(access, hidden)

    def test_gap_and_reconstruction_never_claim_verbatim(self) -> None:
        gap = replace(
            self.record, kind=RecordKind.GAP, verbatim_text=None, speaker=None,
            source_timestamp=None, recovery_note="Unavailable turn in partial retrieval",
        )
        reconstruction = replace(
            gap, kind=RecordKind.RECONSTRUCTION, recovery_note="Approximate summary of the turn",
        )
        for entry in (gap, reconstruction, self.record):
            self.assertTrue(self.archive.append(self.gm, entry))
        self.assertEqual(self.archive.records(self.player), (gap, reconstruction, self.record))
        self.assertIsNone(reconstruction.verbatim_text)
        with self.assertRaises(ValueError):
            replace(gap, verbatim_text="invented quote")
        with self.assertRaises(ValueError):
            replace(reconstruction, recovery_note=None)

    def test_rejects_invalid_source_metadata(self) -> None:
        for changes in (
            {"campaign_id": ""},
            {"chat_id": " "},
            {"source_locator": ""},
            {"speaker": None},
            {"source_timestamp": "2026-02-03T05:06:07"},
            {"source_timestamp": "invalid"},
            {"verbatim_text": None},
            {"verbatim_text": "\ud800"},
            {"recovery_note": "bad category"},
            {"kind": "verbatim"},
            {"visibility": "public"},
            {"attachments": () + ("missing-digest",)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.record, **changes)
        with self.assertRaises(ValueError):
            AttachmentRef("map.png", "example/map", "bogus")

    def test_refuses_existing_unrelated_database(self) -> None:
        other_path = self.path.with_name("unrelated.sqlite3")
        with closing(sqlite3.connect(other_path)) as db, db:
            db.execute("CREATE TABLE unrelated (value TEXT)")
        with self.assertRaises(ArchiveStorageError):
            TranscriptArchive(other_path)
        with closing(sqlite3.connect(other_path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [("unrelated",)])

    def test_allows_empty_verbatim_message(self) -> None:
        empty = replace(self.record, verbatim_text="", chat_title="")
        self.archive.append(self.gm, empty)
        self.assertEqual(self.archive.records(self.player), (empty,))
