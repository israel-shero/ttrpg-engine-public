"""Versioned mechanical command contracts, independent of execution."""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Never, TypedDict

SCHEMA_VERSION = 1
MAX_INTEGER = 2**53 - 1
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
COMMAND_FIELDS = frozenset({
    "schema_version", "campaign_id", "request_id", "intent_id", "action_id",
    "expected_revision", "action", "actor_id", "target_id", "rules_version",
    "visibility", "parameters",
})


class ErrorCode(StrEnum):
    INVALID_COMMAND = "invalid_command"
    UNSUPPORTED_VERSION = "unsupported_version"
    FORBIDDEN = "forbidden"
    REQUEST_CONFLICT = "request_conflict"
    ACTION_CONFLICT = "action_conflict"
    STALE_REVISION = "stale_revision"


class ContractError(ValueError):
    def __init__(self, code: ErrorCode, message: str):
        super().__init__(message)
        self.code = code


class Role(StrEnum):
    PLAYER = "player"
    TRUSTED_GM = "trusted_gm"


class Visibility(StrEnum):
    PUBLIC = "public"
    SECRET = "secret"


class MechanicalKind(StrEnum):
    """Trusted classification of a registered command action."""

    RANDOM = "random"
    DETERMINISTIC = "deterministic"
    UNKNOWN = "unknown"


_RANDOM_ACTIONS = frozenset({
    "pf2e.check",
    "pf2e.cast-spell",
    "encounter.start",
    "combat.strike",
})

_DETERMINISTIC_ACTIONS = frozenset({
    "clock.advance",
    "inventory.apply",
    "continuity.record",
    "combat.turn_sequence",
    "combat.stride",
    "combat.step",
    "combat.raise_shield",
    "encounter.act",
    "encounter.begin_turn",
    "encounter.end_turn",
    "encounter.end",
    "encounter.delay",
    "encounter.return",
    "encounter.ready",
    "encounter.trigger",
    "encounter.use_ready",
})


# The movement reducer stages an economy event carrying the actual move.
_EVENT_TYPES = {
    "pf2e.check": {"check", "check.resolved"},
    "clock.advance": {"clock.advanced", "clock.occurrence_due"},
    "inventory.apply": {"inventory.updated"},
    "combat.stride": {"encounter.act", "encounter.use_ready"},
    "combat.step": {"encounter.act", "encounter.use_ready"},
    "combat.raise_shield": {"encounter.act", "encounter.use_ready"},
    "combat.strike": {"combat.strike", "combat.reactive_shield_strike"},
}


def classify_mechanical_action(action: str) -> MechanicalKind:
    """Classify server-registered action identities; client input is never a classification."""
    if action in _RANDOM_ACTIONS:
        return MechanicalKind.RANDOM
    if action in _DETERMINISTIC_ACTIONS:
        return MechanicalKind.DETERMINISTIC
    return MechanicalKind.UNKNOWN


def classify_mechanical_event(
    action: str, event_type: str, payload: Mapping[str, Any],
) -> MechanicalKind:
    """Bind the trusted command identity to the event actually being appended."""
    if event_type not in _EVENT_TYPES.get(action, {action}):
        return MechanicalKind.UNKNOWN
    if event_type in ("encounter.act", "encounter.use_ready"):
        nested = payload.get("action")
        if (not isinstance(nested, str)
                or nested not in ("combat.stride", "combat.step", "combat.raise_shield")
                or (action != event_type and nested != action)):
            return MechanicalKind.UNKNOWN
    return classify_mechanical_action(action)


class CompletedCommand(TypedDict):
    """Trusted stored command (including server context) and unprojected response."""

    command: dict[str, Any]
    result: dict[str, Any]


class CommandStatus(StrEnum):
    PENDING = "pending"
    COMMITTED = "committed"
    REJECTED = "rejected"


def _invalid(message: str) -> Never:
    raise ContractError(ErrorCode.INVALID_COMMAND, message)


def _identifier(value: object, field: str) -> str:
    if type(value) is not str or not IDENTIFIER.fullmatch(value):
        _invalid(f"invalid {field}")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _invalid("duplicate JSON key")
        result[key] = value
    return result


def _validate_json(value: Any, depth: int = 0) -> None:
    if depth > 32:
        _invalid("parameters exceed maximum nesting")
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                _invalid("parameter keys must be strings")
            _validate_json(key, depth + 1)
            _validate_json(child, depth + 1)
    elif type(value) is list:
        for child in value:
            _validate_json(child, depth + 1)
    elif type(value) is int:
        if abs(value) > MAX_INTEGER:
            _invalid("parameter integer outside interchange range")
    elif type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeError:
            _invalid("invalid Unicode in parameters")
    elif value is not None and type(value) is not bool:
        _invalid("parameters require JSON values and exact integers")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


@dataclass(frozen=True, slots=True)
class Command:
    campaign_id: str
    request_id: str
    intent_id: str
    action_id: str
    expected_revision: int
    action: str
    actor_id: str
    target_id: str | None
    rules_version: str
    visibility: Visibility
    _parameters_json: str

    @classmethod
    def from_json(cls, raw: str) -> "Command":
        try:
            data = json.loads(raw, object_pairs_hook=_pairs)
        except ContractError:
            raise
        except (ValueError, TypeError, RecursionError) as error:
            raise ContractError(ErrorCode.INVALID_COMMAND, "invalid JSON") from error
        return cls.from_mapping(data)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "Command":
        if not isinstance(data, Mapping):
            _invalid("command must be an object")
        version = data.get("schema_version")
        if type(version) is not int:
            _invalid("schema_version must be an integer")
        if version != SCHEMA_VERSION:
            raise ContractError(ErrorCode.UNSUPPORTED_VERSION, "unsupported command version")
        if data.keys() != COMMAND_FIELDS:
            _invalid("unexpected or missing command fields")
        revision = data["expected_revision"]
        if type(revision) is not int or not 0 <= revision <= MAX_INTEGER:
            _invalid("invalid expected_revision")
        visibility = data["visibility"]
        if type(visibility) is not str or visibility not in (Visibility.PUBLIC, Visibility.SECRET):
            _invalid("invalid visibility")
        parameters = data["parameters"]
        if type(parameters) is not dict:
            _invalid("parameters must be an object")
        _validate_json(parameters)
        target = data["target_id"]
        return cls(
            campaign_id=_identifier(data["campaign_id"], "campaign_id"),
            request_id=_identifier(data["request_id"], "request_id"),
            intent_id=_identifier(data["intent_id"], "intent_id"),
            action_id=_identifier(data["action_id"], "action_id"),
            expected_revision=revision,
            action=_identifier(data["action"], "action"),
            actor_id=_identifier(data["actor_id"], "actor_id"),
            target_id=None if target is None else _identifier(target, "target_id"),
            rules_version=_identifier(data["rules_version"], "rules_version"),
            visibility=Visibility(visibility),
            _parameters_json=_json(parameters),
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return json.loads(self._parameters_json)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "campaign_id": self.campaign_id,
            "request_id": self.request_id,
            "intent_id": self.intent_id,
            "action_id": self.action_id,
            "expected_revision": self.expected_revision,
            "action": self.action,
            "actor_id": self.actor_id,
            "target_id": self.target_id,
            "rules_version": self.rules_version,
            "visibility": self.visibility.value,
            "parameters": self.parameters,
        }

    def to_json(self) -> str:
        return _json(self.to_mapping())

    def payload_hash(self) -> str:
        """Hash versioned content with the request key scoped separately."""
        payload = self.to_mapping()
        del payload["request_id"]
        return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PublicResult:
    status: CommandStatus


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Trusted result metadata for a command the service has authorized."""

    status: CommandStatus
    visibility: Visibility
    revision: int | None = None
    receipt_ids: tuple[str, ...] = ()

    def public_view(self) -> PublicResult | None:
        if self.visibility is Visibility.PUBLIC:
            return PublicResult(self.status)
        return None
