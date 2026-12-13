"""Campaign views for already authenticated, campaign-scoped callers."""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ttrpg_engine.contracts import IDENTIFIER, Command, Role, Visibility
from ttrpg_engine.events import EventEnvelope

_PUBLIC_EVENT_TYPES = {"check": "check", "check.resolved": "check", "correction": "correction"}


class ProjectionError(LookupError):
    """Generic error for an unavailable view or cursor."""

    def __init__(self) -> None:
        super().__init__("Campaign view unavailable")


@dataclass(frozen=True, slots=True)
class ViewAccess:
    campaign_id: str
    role: Role

    def __post_init__(self) -> None:
        if not isinstance(self.campaign_id, str) or not IDENTIFIER.fullmatch(self.campaign_id) or not isinstance(self.role, Role):
            raise ProjectionError()


class CampaignViews:
    def __init__(
        self, access: ViewAccess, events: Iterable[EventEnvelope], *, public_id_key: bytes,
    ) -> None:
        if type(public_id_key) is not bytes or len(public_id_key) < 32:
            raise ValueError("public ID key must contain at least 32 bytes")
        self._access = access
        self._events = tuple(event for event in events if event.campaign_id == access.campaign_id)
        self._public_id_key = public_id_key

    def _public_id(self, namespace: str, event: EventEnvelope) -> str:
        body = json.dumps([namespace, event.campaign_id, event.event_id],
                          separators=(",", ":")).encode("utf-8")
        return hmac.digest(self._public_id_key, body, "sha256").hex()

    def _public_events(self) -> Iterable[EventEnvelope]:
        return (
            event for event in self._events
            if event.visibility == Visibility.PUBLIC and event.event_type in _PUBLIC_EVENT_TYPES
        )

    def _require_gm(self) -> None:
        if self._access.role is not Role.TRUSTED_GM:
            raise ProjectionError()

    def public_state(self) -> dict[str, Any]:
        """Only state derivable from the same public stream is visible."""
        latest = next(reversed(tuple(self._public_events())), None)
        return {"last_event": self._public_id("event", latest) if latest else None}

    def public_events(self, *, after: str | None = None, limit: int = 50) -> dict[str, Any]:
        """Page by visible event ID, independent of internal sequence numbers."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ProjectionError()
        found = after is None
        records: list[dict[str, str]] = []
        for event in self._public_events():
            identifier = self._public_id("event", event)
            if not found:
                found = identifier == after
                continue
            if len(records) == limit:
                return {"events": records, "next_cursor": records[-1]["id"]}
            record = {"id": identifier, "kind": _PUBLIC_EVENT_TYPES[event.event_type]}
            if event.receipt_id is not None:
                record["receipt"] = self._public_id("receipt", event)
            records.append(record)
        if not found:
            raise ProjectionError()
        return {"events": records, "next_cursor": None}

    def public_receipt(
        self, identifier: str,
        read_receipt: Callable[[str], Mapping[str, Any] | None] | None = None,
    ) -> dict[str, str]:
        for event in self._public_events():
            if event.receipt_id is not None and self._public_id("receipt", event) == identifier:
                result = {"id": identifier, "status": "recorded"}
                if event.event_type == "check.resolved" and read_receipt is not None:
                    stored = read_receipt(event.receipt_id)
                    check = stored.get("check") if stored is not None else None
                    degree = check.get("final_degree") if isinstance(check, Mapping) else None
                    if degree in ("critical_failure", "failure", "success", "critical_success"):
                        result["degree"] = degree
                return result
        raise ProjectionError()

    def public_check_receipt_id(self, command: Command) -> str | None:
        """Locate the receipt of one public check at its committed revision."""
        for event in self._public_events():
            if (
                event.event_type == "check.resolved" and event.receipt_id is not None
                and event.campaign_id == command.campaign_id
                and event.actor_id == command.actor_id
                and event.sequence == command.expected_revision + 1
                and event.payload.get("action_id") == command.action_id
            ):
                return self._public_id("receipt", event)
        return None

    def gm_state(self) -> dict[str, Any]:
        self._require_gm()
        latest = self._events[-1] if self._events else None
        return {
            "campaign_id": self._access.campaign_id,
            "revision": latest.sequence if latest else 0,
            "world_time": latest.in_world_time if latest else 0,
        }

    def gm_events(self) -> tuple[dict[str, Any], ...]:
        self._require_gm()
        return tuple(event.to_canonical_dict() for event in self._events)

    def gm_receipt(
        self, receipt_id: str, receipts: Mapping[tuple[str, str], Mapping[str, Any]],
    ) -> dict[str, Any]:
        self._require_gm()
        if not any(event.receipt_id == receipt_id for event in self._events):
            raise ProjectionError()
        data = receipts.get((self._access.campaign_id, receipt_id))
        if data is None:
            raise ProjectionError()
        return {"id": receipt_id, "receipt": {key: data[key] for key in ("check", "followup") if key in data}}
