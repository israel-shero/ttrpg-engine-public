"""Append-only immutable event model and deterministic replay."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER

EVENT_SCHEMA_VERSION = 1


class EventError(ValueError):
    """Raised when an event envelope or log operation is invalid."""


@dataclass(frozen=True, slots=True)
class EventEnvelope:
    schema_version: int
    event_id: str
    campaign_id: str
    sequence: int
    causation_id: str | None
    actor_id: str
    rules_version: str
    in_world_time: int
    visibility: str
    receipt_id: str | None
    event_type: str
    payload: Mapping[str, Any]
    rules_source: str

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != EVENT_SCHEMA_VERSION:
            raise EventError("unsupported event schema version")
        for field in ("event_id", "campaign_id", "actor_id", "rules_version", "event_type"):
            _validate_id(getattr(self, field), field)
        for field in ("causation_id", "receipt_id"):
            if (value := getattr(self, field)) is not None:
                _validate_id(value, field)
        if type(self.sequence) is not int or not 1 <= self.sequence <= MAX_INTEGER:
            raise EventError("sequence must be a positive interchange integer")
        if type(self.in_world_time) is not int or not 0 <= self.in_world_time <= MAX_INTEGER:
            raise EventError("in_world_time must be a non-negative interchange integer")
        if not isinstance(self.rules_source, str) or not self.rules_source.strip():
            raise EventError("rules source required")
        _freeze(self.rules_source)
        if self.visibility not in ("public", "secret"):
            raise EventError("invalid visibility")
        if not isinstance(self.payload, Mapping):
            raise EventError("payload must be a mapping")
        object.__setattr__(self, "payload", _freeze(self.payload))

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "campaign_id": self.campaign_id,
            "sequence": self.sequence,
            "causation_id": self.causation_id,
            "actor_id": self.actor_id,
            "rules_version": self.rules_version,
            "in_world_time": self.in_world_time,
            "visibility": self.visibility,
            "receipt_id": self.receipt_id,
            "event_type": self.event_type,
            "payload": _plain(self.payload),
            "rules_source": self.rules_source,
        }

    def canonical_json(self) -> str:
        return _canonical_json(self.to_canonical_dict())

    def event_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _validate_id(value: object, field: str) -> None:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise EventError(f"invalid {field}")


def _freeze(value: Any, depth: int = 0) -> Any:
    if depth > 32:
        raise EventError("event data exceeds maximum nesting")
    if isinstance(value, Mapping):
        frozen = {}
        for key, child in value.items():
            if type(key) is not str:
                raise EventError("event data keys must be strings")
            _freeze(key, depth + 1)
            frozen[key] = _freeze(child, depth + 1)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(child, depth + 1) for child in value)
    if type(value) is int and abs(value) <= MAX_INTEGER:
        return value
    if type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeError as error:
            raise EventError("invalid Unicode in event data") from error
        return value
    if type(value) is bool or value is None:
        return value
    raise EventError("event data requires JSON values and exact interchange integers")


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [_plain(child) for child in value]
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


class EventLog:
    """Append-only, campaign-scoped event log with strict ordering."""

    def __init__(self) -> None:
        self._events: list[EventEnvelope] = []
        self._by_id: dict[str, EventEnvelope] = {}
        self._latest: dict[str, EventEnvelope] = {}

    def append(self, event: EventEnvelope) -> EventEnvelope:
        if not isinstance(event, EventEnvelope):
            raise EventError("event must be EventEnvelope")
        if event.event_id in self._by_id:
            raise EventError("duplicate event_id")
        previous = self._latest.get(event.campaign_id)
        expected = previous.sequence + 1 if previous else 1
        if event.sequence != expected:
            raise EventError(f"expected sequence {expected}, got {event.sequence}")
        if previous and event.in_world_time < previous.in_world_time:
            raise EventError("in-world time must not move backwards")
        if event.causation_id is not None:
            cause = self._by_id.get(event.causation_id)
            if cause is None or cause.campaign_id != event.campaign_id:
                raise EventError("causation must reference an earlier event in the same campaign")
        if event.event_type == "correction" and (
            event.causation_id is None or event.payload.get("corrects") != event.causation_id
        ):
            raise EventError("correction must identify the original event")

        self._events.append(event)
        self._by_id[event.event_id] = event
        self._latest[event.campaign_id] = event
        return event

    def events(self, campaign_id: str | None = None) -> list[EventEnvelope]:
        if campaign_id is None:
            return list(self._events)
        return [e for e in self._events if e.campaign_id == campaign_id]

    def snapshot(self, campaign_id: str, reducer: Reducer) -> Snapshot:
        events = self.events(campaign_id)
        state = reducer.initial_state(campaign_id)
        for event in events:
            state = reducer.apply(state, event)
        state = _freeze(state)
        return Snapshot(campaign_id=campaign_id, sequence=len(events),
                        last_event_id=events[-1].event_id if events else None,
                        state=state, checksum=state_checksum(state))


@dataclass(frozen=True, slots=True)
class Snapshot:
    campaign_id: str
    sequence: int
    last_event_id: str | None
    state: Any
    checksum: str


def state_checksum(state: Any) -> str:
    canonical = _canonical_json(_plain(_freeze(state)))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Reducer(Protocol):
    """Pure, version-aware campaign state reduction."""

    def initial_state(self, campaign_id: str) -> Any:
        ...

    def apply(self, state: Any, event: EventEnvelope) -> Any:
        ...


def replay(log: EventLog, campaign_id: str, reducer: Reducer) -> Snapshot:
    return log.snapshot(campaign_id, reducer)
