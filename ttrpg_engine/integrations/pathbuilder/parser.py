"""Pathbuilder 2e file parsers for JSON exports and backup formats.

Observed formats; not guaranteed public APIs. Native PBEX is an opaque
binary format with an embedded JSON payload.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field

from ttrpg_engine.integrations.common.records import (
    Edition,
    ExternalId,
    FileParser,
    InvalidRecord,
    JSONValue,
    Provenance,
    RawRecord,
    parse_json_object,
)

PBEX_MAGIC = b"PBEX"
PBEX_VERSION = 1
WEB_SAVE_NAMESPACE = "web-save"


@dataclass(frozen=True, slots=True)
class PathbuilderPartyBackup:
    """Exact web backup bytes and its raw character records in saved order."""

    payload: bytes = field(repr=False)
    records: tuple[RawRecord, ...] = field(repr=False)
    edition: Edition
    provenance: Provenance


def _serialized_object(value: object) -> tuple[bytes, dict[str, JSONValue]]:
    if not isinstance(value, str):
        raise InvalidRecord("native web backup entries must be serialized JSON objects")
    try:
        payload = value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidRecord("invalid UTF-8 in native web backup entry") from None
    return payload, parse_json_object(payload)


class PathbuilderPartyBackupParser:
    """Read an observed native web JSON party backup without applying build choices."""

    def __init__(self, edition: Edition, provenance: Provenance) -> None:
        self._edition = edition
        self._provenance = provenance

    def parse(self, payload: bytes) -> PathbuilderPartyBackup:
        data = parse_json_object(payload)
        saves = data.get("saves")
        order = data.get("saveIDs")
        if not isinstance(saves, dict) or not isinstance(order, list):
            raise InvalidRecord("native web backup requires saves and saveIDs")

        remaining = dict(saves)
        records: list[RawRecord] = []
        for entry in order:
            _, details = _serialized_object(entry)
            web_id = details.get("webID")
            if not isinstance(web_id, str) or not web_id or web_id.strip() != web_id:
                raise InvalidRecord("native web backup contains an invalid webID")
            if web_id not in remaining:
                raise InvalidRecord("native web backup order contains an unknown or duplicate webID")
            raw, save = _serialized_object(remaining.pop(web_id))
            if save.get("webID") != web_id:
                raise InvalidRecord("native web save identity does not match its backup key")
            records.append(RawRecord(
                ExternalId("pathbuilder", WEB_SAVE_NAMESPACE, web_id), self._edition, self._provenance, raw,
            ))
        if remaining:
            raise InvalidRecord("native web backup order omits saved characters")
        return PathbuilderPartyBackup(payload, tuple(records), self._edition, self._provenance)


@dataclass(frozen=True, slots=True)
class PathbuilderRawRecord:
    """Raw Pathbuilder record with format detection."""

    format: str
    payload: bytes
    edition: Edition
    external_id: ExternalId
    provenance: Provenance


class PathbuilderJSONParser(FileParser):
    """Parser for Pathbuilder 2e JSON export format."""

    def __init__(self, edition: Edition, provenance: Provenance) -> None:
        self._edition = edition
        self._provenance = provenance

    def parse(self, payload: bytes) -> RawRecord:
        if not isinstance(payload, bytes) or not payload:
            raise InvalidRecord("empty payload")
        data = parse_json_object(payload)
        build = data.get("build")
        if isinstance(build, dict):
            character_id = build.get("id")
        else:
            character_id = None
        if not isinstance(character_id, str):
            character_id = data.get("id")
        if not isinstance(character_id, str):
            raise InvalidRecord("character ID must be a string")
        external_id = ExternalId("pathbuilder", "character", character_id)
        return RawRecord(external_id, self._edition, self._provenance, payload)


class PathbuilderPBEXParser(FileParser):
    """Parser for Pathbuilder 2e native PBEX backup format.

    PBEX format (observed):
    - 4-byte magic: "PBEX"
    - 1-byte version: currently 1
    - 4-byte little-endian uncompressed size
    - zlib-compressed JSON payload
    """

    def __init__(self, edition: Edition, provenance: Provenance) -> None:
        self._edition = edition
        self._provenance = provenance

    def parse(self, payload: bytes) -> RawRecord:
        if not isinstance(payload, bytes) or len(payload) < 9:
            raise InvalidRecord("PBEX payload too small")
        if payload[:4] != PBEX_MAGIC:
            raise InvalidRecord("invalid PBEX magic")
        if payload[4] != PBEX_VERSION:
            raise InvalidRecord(f"unsupported PBEX version: {payload[4]}")
        uncompressed_size = int.from_bytes(payload[5:9], "little")
        if uncompressed_size > 10 * 1024 * 1024:
            raise InvalidRecord("uncompressed size exceeds limit")
        try:
            decompressed = zlib.decompress(payload[9:])
        except zlib.error as exc:
            raise InvalidRecord("PBEX decompression failed") from exc
        if len(decompressed) != uncompressed_size:
            raise InvalidRecord("decompressed size mismatch")
        # Return the original PBEX payload to preserve roundtrip fidelity
        json_parser = PathbuilderJSONParser(self._edition, self._provenance)
        # We need to create a RawRecord with the original PBEX payload
        # But the JSON parser expects JSON, so we parse the decompressed version
        # to get the external_id, then create a new RawRecord with original payload
        temp_raw = json_parser.parse(decompressed)
        return RawRecord(temp_raw.external_id, self._edition, self._provenance, payload)


class PathbuilderFileParser(FileParser):
    """Auto-detecting Pathbuilder file parser for JSON and PBEX formats."""

    def __init__(self, edition: Edition, provenance: Provenance) -> None:
        self._json_parser = PathbuilderJSONParser(edition, provenance)
        self._pbex_parser = PathbuilderPBEXParser(edition, provenance)

    def parse(self, payload: bytes) -> RawRecord:
        if payload.startswith(PBEX_MAGIC):
            return self._pbex_parser.parse(payload)
        return self._json_parser.parse(payload)
