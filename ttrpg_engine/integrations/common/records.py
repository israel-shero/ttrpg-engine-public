"""Versioned provider records and offline adapter protocols."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Protocol, TypeAlias
from urllib.parse import urlsplit

JSONValue: TypeAlias = (
    "None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]"
)
MAX_RECORD_BYTES = 2 * 1024 * 1024


class InvalidRecord(ValueError):
    """An input failed structural validation."""


class EditionMismatch(ValueError):
    """The declared source edition has no mapping to the target edition."""


class Capability(Enum):
    FILE_IMPORT = "file_import"
    ONLINE_READ = "online_read"


@dataclass(frozen=True)
class Edition:
    system: str
    version: str

    def __post_init__(self) -> None:
        if not self.system.strip() or not self.version.strip():
            raise InvalidRecord("system and edition are required")


@dataclass(frozen=True)
class ExternalId:
    provider: str
    namespace: str
    value: str = field(repr=False)

    def __post_init__(self) -> None:
        if not all(part.strip() for part in (self.provider, self.namespace, self.value)):
            raise InvalidRecord("provider, namespace and external ID are required")


@dataclass(frozen=True)
class License:
    identifier: str
    attribution: str

    def __post_init__(self) -> None:
        if not self.identifier.strip() or not self.attribution.strip():
            raise InvalidRecord("license identifier and attribution are required")


@dataclass(frozen=True)
class Provenance:
    schema_version: str
    captured_at: datetime
    license: License
    source_url: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.schema_version.strip() or self.captured_at.utcoffset() is None:
            raise InvalidRecord("schema version and timezone-aware capture time are required")
        if self.source_url is not None:
            try:
                url = urlsplit(self.source_url)
                valid = (
                    url.scheme == "https" and url.hostname
                    and url.username is None and url.password is None
                    and "?" not in self.source_url and "#" not in self.source_url
                    and "\\" not in self.source_url
                    and not any(ord(char) <= 32 or ord(char) == 127 for char in self.source_url)
                    and (url.port is None or 1 <= url.port <= 65535)
                )
            except ValueError:
                valid = False
            if not valid:
                raise InvalidRecord("source URL must be a sanitized HTTPS reference")


@dataclass(frozen=True)
class RawRecord:
    external_id: ExternalId
    edition: Edition
    provenance: Provenance
    payload: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.payload, bytes) or not 0 < len(self.payload) <= MAX_RECORD_BYTES:
            raise InvalidRecord("record payload must be nonempty bounded bytes")

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()


def _unique_object(pairs: list[tuple[str, JSONValue]]) -> dict[str, JSONValue]:
    result: dict[str, JSONValue] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidRecord("duplicate JSON member")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise InvalidRecord("non-finite JSON number")


def _finite_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise InvalidRecord("non-finite JSON number")
    return value


def parse_json_object(payload: bytes) -> dict[str, JSONValue]:
    """Parse bounded UTF-8 JSON with stable, content-free error messages."""
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_RECORD_BYTES:
        raise InvalidRecord("record payload must be nonempty bounded bytes")
    try:
        value = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError):
        raise InvalidRecord("malformed JSON record") from None
    if not isinstance(value, dict):
        raise InvalidRecord("JSON record must be an object")
    return value


@dataclass(frozen=True)
class Field:
    """A normalized JSON value and its source locator within the raw record."""

    value_json: bytes = field(repr=False)
    source_locator: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.source_locator.strip():
            raise InvalidRecord("field source locator is required")
        # A wrapper provides the same structural validation as raw JSON.
        value = parse_json_object(b'{"value":' + self.value_json + b"}")
        if value.keys() != {"value"}:
            raise InvalidRecord("expected one normalized field value")
        object.__setattr__(
            self, "value_json", json.dumps(value["value"], sort_keys=True, allow_nan=False).encode()
        )

    @classmethod
    def from_value(cls, value: JSONValue, source_locator: str) -> Field:
        try:
            encoded = json.dumps(value, allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError, OverflowError):
            raise InvalidRecord("invalid normalized field value") from None
        return cls(encoded, source_locator)


@dataclass(frozen=True)
class NormalizedRecord:
    raw: RawRecord
    edition: Edition
    fields: Mapping[str, Field] = field(repr=False)
    unmapped: tuple[str, ...] = field(default=(), repr=False)
    ambiguous: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        fields = dict(self.fields)
        if any(not key.strip() for key in fields):
            raise InvalidRecord("normalized field name is required")
        object.__setattr__(self, "fields", MappingProxyType(fields))
        object.__setattr__(self, "unmapped", tuple(self.unmapped))
        object.__setattr__(self, "ambiguous", tuple(self.ambiguous))


class FileParser(Protocol):
    def parse(self, payload: bytes) -> RawRecord:
        """Parse bytes and preserve the authorized original."""


class EditionMapper(Protocol):
    def normalize(self, raw: RawRecord, target: Edition) -> NormalizedRecord:
        """Map explicitly supported editions and raise EditionMismatch otherwise."""


@dataclass(frozen=True)
class EditionMapping:
    source: Edition
    target: Edition


@dataclass(frozen=True)
class Provider:
    name: str
    capabilities: frozenset[Capability]
    edition_mappings: frozenset[EditionMapping] = frozenset()

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise InvalidRecord("provider name is required")
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        object.__setattr__(self, "edition_mappings", frozenset(self.edition_mappings))

    def parse_file(self, parser: FileParser, payload: bytes) -> RawRecord:
        if Capability.FILE_IMPORT not in self.capabilities:
            raise InvalidRecord("provider does not support file imports")
        if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_RECORD_BYTES:
            raise InvalidRecord("record payload must be nonempty bounded bytes")
        raw = parser.parse(payload)
        if raw.external_id.provider != self.name or raw.payload != payload:
            raise InvalidRecord("parser did not preserve the provider and original payload")
        return raw

    def normalize(
        self, mapper: EditionMapper, raw: RawRecord, target: Edition
    ) -> NormalizedRecord:
        if raw.external_id.provider != self.name:
            raise InvalidRecord("raw record belongs to a different provider")
        if EditionMapping(raw.edition, target) not in self.edition_mappings:
            raise EditionMismatch("provider does not support this source and target edition")
        normalized = mapper.normalize(raw, target)
        if normalized.raw != raw:
            raise InvalidRecord("mapper did not preserve the raw record")
        if normalized.edition != target:
            raise EditionMismatch("mapper returned a different target edition")
        return normalized
