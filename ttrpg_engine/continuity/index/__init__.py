"""Compact retrieval from trusted audience-classified continuity summaries."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
import json
from typing import Literal

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER, Role, Visibility
from ttrpg_engine.continuity.archive import RecordKind, TranscriptArchive, TranscriptRecord
from ttrpg_engine.projections import ProjectionError, ViewAccess
from ttrpg_engine.time import CalendarDate

PacketFormat = Literal["json", "markdown"]


class EntryKind(StrEnum):
    CHECKPOINT = "checkpoint"
    RESOURCE = "resource"
    QUESTION = "question"
    COMMITMENT = "commitment"
    FACT = "fact"
    RELATIONSHIP = "relationship"


class Knowledge(StrEnum):
    KNOWN = "known"
    CLAIMED = "claimed"
    INFERRED = "inferred"


def _identifier(value: str) -> None:
    if type(value) is not str or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid continuity identifier")


@dataclass(frozen=True, slots=True)
class ArchiveRef:
    """Internal reference to a specific record within the index's campaign."""

    campaign_id: str
    chat_id: str
    turn_id: str
    kind: RecordKind

    def __post_init__(self) -> None:
        _identifier(self.campaign_id)
        if not isinstance(self.kind, RecordKind):
            raise ValueError("invalid source kind")
        for value in (self.chat_id, self.turn_id):
            if type(value) is not str or not value.strip():
                raise ValueError("invalid source identity")
            value.encode("utf-8")

    @classmethod
    def from_record(cls, record: TranscriptRecord) -> ArchiveRef:
        return cls(record.campaign_id, record.chat_id, record.turn_id, record.kind)

    def source_id(self) -> str:
        identity = json.dumps([self.campaign_id, self.chat_id, self.turn_id, self.kind])
        return sha256(identity.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """One trusted summary. Classify every field and use audience-safe event IDs.

    Use an authoritative revision for precedence and a stable key across revisions.
    A newer inactive entry withdraws the key from compact packets for its audience.
    The date is a campaign calendar date approved for the same audience.
    """

    campaign_id: str
    key: str
    revision: int
    kind: EntryKind
    summary: str
    knowledge: Knowledge
    visibility: Visibility
    date: CalendarDate
    entity_ids: tuple[str, ...]
    event_ids: tuple[str, ...]
    sources: tuple[ArchiveRef, ...]
    active: bool = True
    rules_version: str | None = None

    def __post_init__(self) -> None:
        _identifier(self.campaign_id)
        _identifier(self.key)
        if self.rules_version is not None:
            _identifier(self.rules_version)
        if type(self.revision) is not int or not 1 <= self.revision <= MAX_INTEGER:
            raise ValueError("invalid continuity revision")
        if not (
            isinstance(self.kind, EntryKind) and isinstance(self.knowledge, Knowledge)
            and isinstance(self.visibility, Visibility) and type(self.active) is bool
        ):
            raise ValueError("invalid continuity classification")
        if type(self.summary) is not str or not self.summary.strip():
            raise ValueError("continuity summary required")
        self.summary.encode("utf-8")
        if not isinstance(self.date, CalendarDate) or any(
            type(part) is not int or not 1 <= part <= MAX_INTEGER
            for part in (self.date.year, self.date.month, self.date.day)
        ):
            raise ValueError("invalid campaign date")
        for identifiers in (self.entity_ids, self.event_ids):
            if not isinstance(identifiers, tuple):
                raise ValueError("continuity identifiers must be tuples")
            for identifier in identifiers:
                _identifier(identifier)
        if self.kind is EntryKind.RELATIONSHIP and len(set(self.entity_ids)) < 2:
            raise ValueError("relationships require two distinct entities")
        if not isinstance(self.sources, tuple) or not self.sources or not all(
            isinstance(ref, ArchiveRef) for ref in self.sources
        ):
            raise ValueError("continuity entries require archive sources")


@dataclass(frozen=True, slots=True)
class Packet:
    content: str
    byte_count: int
    estimated_tokens: int
    truncated: bool


def _date(entry: IndexEntry) -> tuple[int, int, int]:
    return entry.date.year, entry.date.month, entry.date.day


def _wire(entry: IndexEntry) -> dict[str, object]:
    year, month, day = _date(entry)
    return {
        "key": entry.key,
        "kind": entry.kind,
        "knowledge": entry.knowledge,
        "summary": entry.summary,
        "date": f"{year:04d}-{month:02d}-{day:02d}",
        "entity_ids": sorted(set(entry.entity_ids)),
        "event_ids": sorted(set(entry.event_ids)),
        "source_ids": sorted({ref.source_id() for ref in entry.sources}),
        "active": entry.active,
        "rules_version": entry.rules_version,
    }


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _markdown(record: dict[str, object]) -> str:
    # Escape all punctuation that can introduce Markdown or raw HTML. Keep each
    # record on one line so summary text cannot create headings or new links.
    escaped = {
        key: "".join(
            character if character.isalnum() or character == " " else f"&#{ord(character)};"
            for character in str(value)
        )
        for key, value in record.items()
    }
    return (
        f'- **{escaped["kind"]} ({escaped["knowledge"]})** {escaped["summary"]}'
        f' · key {escaped["key"]} · date {escaped["date"]} · active {escaped["active"]}'
        f' · rules {escaped["rules_version"]} · entities {escaped["entity_ids"]} · events {escaped["event_ids"]}'
        f' · sources {escaped["source_ids"]}\n'
    )


class ContinuityIndex:
    """A read-only snapshot for an already authenticated campaign view.

    A row is eligible only when every cited archive record is visible in this
    view. The trusted producer supplies audience-safe summaries, entity and
    event IDs, and dates. The index never copies raw transcript or event data.
    Build a fresh snapshot for a newly published set of summaries.
    """

    def __init__(
        self, access: ViewAccess, archive: TranscriptArchive, entries: Iterable[IndexEntry],
    ) -> None:
        self._sources = {
            ArchiveRef.from_record(record).source_id(): record
            for record in archive.records(access)
        }
        by_revision: dict[tuple[EntryKind, str, int], IndexEntry] = {}
        for entry in entries:
            if entry.campaign_id != access.campaign_id:
                continue
            if entry.visibility is Visibility.SECRET and access.role is not Role.TRUSTED_GM:
                continue
            if any(ref.source_id() not in self._sources for ref in entry.sources):
                continue
            key = entry.kind, entry.key, entry.revision
            previous = by_revision.setdefault(key, entry)
            if previous != entry:
                raise ValueError("conflicting continuity entries at the same revision")
        self._history = tuple(sorted(
            by_revision.values(), key=lambda entry: (-entry.revision, entry.kind, entry.key),
        ))

    def resolve_source(self, source_id: str) -> TranscriptRecord:
        """Resolve an opaque reference under the same authenticated view."""
        record = self._sources.get(source_id)
        if record is None:
            raise ProjectionError()
        return record

    def compact(self, *, max_bytes: int, format: PacketFormat = "json") -> Packet:
        """Emit the latest visible checkpoint and active, current entries."""
        current: dict[tuple[EntryKind, str], IndexEntry] = {}
        for entry in self._history:
            key = (entry.kind, "" if entry.kind is EntryKind.CHECKPOINT else entry.key)
            current.setdefault(key, entry)
        checkpoint = current.pop((EntryKind.CHECKPOINT, ""), None)
        if checkpoint is not None and not checkpoint.active:
            checkpoint = None
        ordered = (
            entry for kind in EntryKind for entry in current.values()
            if entry.kind is kind and entry.active
        )
        return _packet(checkpoint, ordered, max_bytes, format)

    def expand(
        self, *, max_bytes: int, format: PacketFormat = "json", entity_id: str | None = None,
        event_id: str | None = None, date: CalendarDate | None = None, offset: int = 0,
    ) -> Packet:
        """Retrieve visible history matching all supplied selectors, newest first."""
        if entity_id is None and event_id is None and date is None:
            raise ValueError("continuity expansion requires a selector")
        if type(offset) is not int or offset < 0:
            raise ValueError("invalid continuity expansion offset")
        matching = (
            entry for entry in self._history
            if (entity_id is None or entity_id in entry.entity_ids)
            and (event_id is None or event_id in entry.event_ids)
            and (date is None or _date(entry) == (date.year, date.month, date.day))
        )
        page = (entry for index, entry in enumerate(matching) if index >= offset)
        return _packet(None, page, max_bytes, format)


def _packet(
    checkpoint: IndexEntry | None, entries: Iterable[IndexEntry], max_bytes: int,
    format: PacketFormat,
) -> Packet:
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("invalid packet byte budget")
    render: Callable[[dict[str, object]], str]
    if format == "json":
        render = _json
        separator = ","
        prefix = '{"checkpoint":' + (_json(_wire(checkpoint)) if checkpoint else "null") + ',"entries":['
        suffix = ']}'
    elif format == "markdown":
        render = _markdown
        separator = ""
        prefix = "# Continuity\n"
        if checkpoint:
            prefix += _markdown(_wire(checkpoint))
        suffix = ""
    else:
        raise ValueError("unsupported packet format")

    used = len((prefix + suffix).encode("utf-8"))
    if used > max_bytes:
        raise ValueError("packet byte budget cannot hold the packet header and checkpoint")

    rendered: list[str] = []
    truncated = False
    for entry in entries:
        row = render(_wire(entry))
        added = len(row.encode("utf-8")) + (len(separator) if rendered else 0)
        if used + added > max_bytes:
            truncated = True
            break
        rendered.append(row)
        used += added
    content = prefix + separator.join(rendered) + suffix
    return Packet(content, used, (used + 3) // 4, truncated)
