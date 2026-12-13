"""Append-only transcript storage for authenticated, campaign-scoped callers."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from ttrpg_engine.contracts import IDENTIFIER, Role, Visibility
from ttrpg_engine.projections import ProjectionError, ViewAccess


_APPLICATION_ID = 0x54545241
_SCHEMA_VERSION = 1


class RecordKind(StrEnum):
    VERBATIM = "verbatim"
    GAP = "gap"
    RECONSTRUCTION = "reconstruction"


class ArchiveStorageError(RuntimeError):
    """The selected file is not an archive of a supported version."""


class ArchiveConflict(ValueError):
    """A record with the same source identity already has different content."""


def _utf8(value: str, field: str, *, allow_empty: bool = False) -> None:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"invalid {field}")
    value.encode("utf-8")


@dataclass(frozen=True, slots=True)
class AttachmentRef:
    filename: str
    source_locator: str
    sha256_hex: str

    def __post_init__(self) -> None:
        _utf8(self.filename, "filename")
        _utf8(self.source_locator, "source_locator")
        if not isinstance(self.sha256_hex, str) or not re.fullmatch("[0-9a-f]{64}", self.sha256_hex):
            raise ValueError("attachment SHA-256 must contain 64 lowercase hex digits")

    @classmethod
    def from_bytes(cls, filename: str, source_locator: str, data: bytes) -> AttachmentRef:
        return cls(filename, source_locator, sha256(data).hexdigest())


@dataclass(frozen=True, slots=True)
class TranscriptRecord:
    campaign_id: str
    chat_id: str
    turn_id: str
    source_locator: str
    visibility: Visibility
    kind: RecordKind
    chat_title: str | None = None
    speaker: str | None = None
    source_timestamp: str | None = None
    verbatim_text: str | None = None
    recovery_note: str | None = None
    attachments: tuple[AttachmentRef, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.campaign_id, str) or not IDENTIFIER.fullmatch(self.campaign_id):
            raise ValueError("invalid campaign_id")
        if not isinstance(self.visibility, Visibility) or not isinstance(self.kind, RecordKind):
            raise ValueError("invalid visibility or record kind")
        for value, field in (
            (self.chat_id, "chat_id"), (self.turn_id, "turn_id"),
            (self.source_locator, "source_locator"),
        ):
            _utf8(value, field)
        for optional, field in (
            (self.chat_title, "chat_title"), (self.speaker, "speaker"),
        ):
            if optional is not None:
                _utf8(optional, field, allow_empty=field == "chat_title")
        if self.source_timestamp is not None:
            _utf8(self.source_timestamp, "source_timestamp")
            if datetime.fromisoformat(self.source_timestamp).utcoffset() is None:
                raise ValueError("source_timestamp must include a UTC offset")
        if self.kind is RecordKind.VERBATIM:
            if self.speaker is None or self.verbatim_text is None or self.recovery_note is not None:
                raise ValueError("verbatim records require identified speaker and exact text")
            _utf8(self.verbatim_text, "verbatim_text", allow_empty=True)
        else:
            if self.verbatim_text is not None or self.recovery_note is None:
                raise ValueError("gaps and reconstructions require a note")
            _utf8(self.recovery_note, "recovery_note")
        if not isinstance(self.attachments, tuple) or not all(
            isinstance(ref, AttachmentRef) for ref in self.attachments
        ):
            raise ValueError("attachments must be a tuple of AttachmentRef instances")


def _decode(payload: str) -> TranscriptRecord:
    fields: dict[str, Any] = json.loads(payload)
    fields["visibility"] = Visibility(fields["visibility"])
    fields["kind"] = RecordKind(fields["kind"])
    fields["attachments"] = tuple(AttachmentRef(**ref) for ref in fields["attachments"])
    return TranscriptRecord(**fields)


class TranscriptArchive:
    """SQLite archive for trusted importers and authenticated view access.

    Use a separate archive file in a private directory. Access to the SQLite
    file grants access to all material. Importers classify the whole record,
    including its title, locator, note and attachments. Namespace chat IDs by
    their source when native IDs can collide.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).absolute()
        try:
            os.close(os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            application = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (application, version) == (_APPLICATION_ID, _SCHEMA_VERSION):
                return
            if application or version or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise ArchiveStorageError("unsupported transcript archive file")
            db.execute("""
                CREATE TABLE transcript_entries_v1 (
                    sequence INTEGER PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    visibility TEXT NOT NULL CHECK (visibility IN ('public', 'secret')),
                    payload TEXT NOT NULL,
                    UNIQUE (campaign_id, chat_id, turn_id, kind)
                )
            """)
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def append(self, access: ViewAccess, record: TranscriptRecord) -> bool:
        """Append from trusted GM scope. A byte-identical retry returns False."""
        if access.role is not Role.TRUSTED_GM or access.campaign_id != record.campaign_id:
            raise ProjectionError()
        key = (record.campaign_id, record.chat_id, record.turn_id, record.kind)
        payload = json.dumps(asdict(record), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT payload FROM transcript_entries_v1
                WHERE campaign_id = ? AND chat_id = ? AND turn_id = ? AND kind = ?
            """, key).fetchone()
            if row is not None:
                if row[0] != payload:
                    raise ArchiveConflict("conflicting transcript record")
                return False
            db.execute("""
                INSERT INTO transcript_entries_v1
                    (campaign_id, chat_id, turn_id, kind, visibility, payload)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (*key, record.visibility, payload))
        return True

    def records(self, access: ViewAccess) -> tuple[TranscriptRecord, ...]:
        """Return available records in append order, with no completeness claim."""
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute("""
                SELECT payload FROM transcript_entries_v1
                WHERE campaign_id = ? AND (visibility = 'public' OR ?)
                ORDER BY sequence
            """, (access.campaign_id, access.role is Role.TRUSTED_GM))
            return tuple(_decode(payload) for (payload,) in rows)
