"""Pure, revision-bound reconciliation against one authorized target snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType

from .records import Edition, EditionMismatch, ExternalId, Field, InvalidRecord, NormalizedRecord


class PreviewStatus(Enum):
    READY = "ready"
    DUPLICATE = "duplicate"
    REVISION_CONFLICT = "revision_conflict"
    REQUIRES_REVIEW = "requires_review"


@dataclass(frozen=True)
class AppliedImport:
    external_id: ExternalId
    content_hash: str
    schema_version: str


@dataclass(frozen=True)
class TargetSnapshot:
    target_id: str = field(repr=False)
    edition: Edition
    revision: int
    fields: Mapping[str, Field] = field(repr=False)
    imports: frozenset[AppliedImport] = field(default_factory=frozenset, repr=False)

    def __post_init__(self) -> None:
        if not self.target_id.strip() or type(self.revision) is not int or self.revision < 0:
            raise InvalidRecord("target ID and nonnegative revision are required")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        object.__setattr__(self, "imports", frozenset(self.imports))


@dataclass(frozen=True)
class FieldChange:
    name: str
    before: Field | None
    after: Field


@dataclass(frozen=True)
class ImportPreview:
    target_id: str = field(repr=False)
    expected_revision: int
    status: PreviewStatus
    record: NormalizedRecord = field(repr=False)
    identity: AppliedImport = field(repr=False)
    changes: tuple[FieldChange, ...] = field(default=(), repr=False)

    def redacted(self) -> dict[str, str]:
        """Return status only for a caller authorized to know a preview was attempted."""
        return {"status": self.status.value}


def reconcile(
    record: NormalizedRecord, snapshot: TargetSnapshot, *, expected_revision: int
) -> ImportPreview:
    if type(expected_revision) is not int or expected_revision < 0:
        raise InvalidRecord("expected revision must be a nonnegative integer")
    if record.edition != snapshot.edition:
        raise EditionMismatch("normalized record edition does not match the target")
    identity = AppliedImport(
        record.raw.external_id, record.raw.content_hash, record.raw.provenance.schema_version
    )
    changes: tuple[FieldChange, ...] = ()
    if expected_revision != snapshot.revision:
        status = PreviewStatus.REVISION_CONFLICT
    elif identity in snapshot.imports:
        status = PreviewStatus.DUPLICATE
    else:
        changes = tuple(
            FieldChange(key, snapshot.fields.get(key), proposed)
            for key, proposed in sorted(record.fields.items())
            if key not in snapshot.fields or snapshot.fields[key].value_json != proposed.value_json
        )
        status = (
            PreviewStatus.REQUIRES_REVIEW
            if record.unmapped or record.ambiguous
            else PreviewStatus.READY
        )
    return ImportPreview(snapshot.target_id, expected_revision, status, record, identity, changes)
