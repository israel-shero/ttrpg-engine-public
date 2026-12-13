"""Authenticated, narrow typed service API over CommandService and projections."""

from __future__ import annotations

import hmac
import json
import re
import secrets
from collections.abc import Callable, Mapping
from typing import Any

from ttrpg_engine.api.model import (
    API_VERSION,
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    MAX_REQUEST_BYTES,
    ApiError,
    ApiResponse,
)
from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Visibility
from ttrpg_engine.continuity.updates import ACTION as CONTINUITY_UPDATE
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.migration.player_checkpoint import ReviewedPlayerCheckpoint
from ttrpg_engine.projections import CampaignViews, ProjectionError
from ttrpg_engine.projections.campaigns import CampaignIndex
from ttrpg_engine.security import AccessDenied, CampaignAuthorization, Operation


_PUBLIC_ID_KEY = secrets.token_bytes(32)
_CAMPAIGN_PAGE_LIMIT = 50
_PUBLIC_REF = re.compile(r"[0-9a-f]{64}")


def _error_response(status_code: int, code: str, message: str) -> ApiResponse:
    return ApiResponse(
        api_version=API_VERSION,
        status_code=status_code,
        ok=False,
        error=ApiError(status_code=status_code, code=code, message=message),
    )


def _extract_bearer_token(headers: Mapping[str, str]) -> str:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if not auth.startswith("Bearer "):
        raise AccessDenied()
    token = auth[7:].strip()
    if not token:
        raise AccessDenied()
    return token


class GrantedCheckExecutor:
    """Resolve only grants supplied by trusted server-side campaign state."""

    def __init__(
        self, commands: CommandService, grant: Callable[[Command], ActionSlot | None],
    ) -> None:
        self._commands = commands
        self._grant = grant

    def execute(self, command: Command, *, access: ActorAccess) -> dict[str, Any]:
        slot = self._grant(command)
        if slot is None:
            raise ContractError(ErrorCode.FORBIDDEN, "action unavailable")
        return self._commands.resolve(self._commands.declare(command, slot, access), access)


class ServiceAPI:
    """Narrow, versioned, authenticated service API.

    Assumptions:
    - TLS is terminated at the edge or verified via `require_tls=True` (`x-forwarded-proto: https`).
    - All requests are authenticated via Bearer session tokens against `Directory`.
    - No generic DB update, arbitrary dice, or unsanctioned bypass endpoints exist.
    """

    def __init__(
        self,
        *,
        auth: CampaignAuthorization,
        command_service: Any,
        repository: Any,
        require_tls: bool = True,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        public_id_key: bytes = _PUBLIC_ID_KEY,
        campaign_index: CampaignIndex | None = None,
        player_checkpoint: Callable[[str], ReviewedPlayerCheckpoint | None] | None = None,
        next_player_command: Callable[[str, tuple[EventEnvelope, ...]], Command | None] | None = None,
        disclose_checkpoint_revision: bool = False,
        runtime_grants: DurableCheckGrants | None = None,
        runtime_check_policy: Callable[[str, str], RuntimeCheckPolicy | None] | None = None,
    ) -> None:
        if type(public_id_key) is not bytes or len(public_id_key) < 32:
            raise ValueError("public ID key must contain at least 32 bytes")
        self._auth = auth
        self._commands = command_service
        self._repo = repository
        self._require_tls = require_tls
        self._max_request_bytes = max_request_bytes
        self._public_id_key = public_id_key
        self._campaign_index = campaign_index
        self._player_checkpoint = player_checkpoint
        self._next_player_command = next_player_command
        self._disclose_checkpoint_revision = disclose_checkpoint_revision
        if (runtime_grants is None) != (runtime_check_policy is None):
            raise ValueError("runtime grants require a trusted campaign policy")
        self._runtime_grants = runtime_grants
        self._runtime_check_policy = runtime_check_policy

    @property
    def campaign_discovery_enabled(self) -> bool:
        return self._campaign_index is not None

    def _campaign_reference(self, label: str, *parts: str) -> str:
        message = json.dumps([label, *parts], separators=(",", ":")).encode()
        return hmac.digest(self._public_id_key, message, "sha256").hex()

    def _authorized_campaigns(
        self, index: CampaignIndex, token: str, principal: str,
    ) -> dict[str, str]:
        eligible = {}
        for campaign_id in set(index.campaign_ids(principal)):
            try:
                access = self._auth.authorize(token, campaign_id, Operation.PLAYER_READ)
            except AccessDenied:
                continue
            if access.principal_id == principal:
                eligible[self._campaign_reference("campaign", principal, campaign_id)] = campaign_id
        return eligible

    def list_campaigns(
        self, headers: Mapping[str, str], *, cursor: str | None, limit: int,
    ) -> ApiResponse:
        """Enumerate current eligible campaigns without exposing internal IDs."""
        try:
            self._check_transport(headers)
            token = _extract_bearer_token(headers)
            principal = self._auth.principal(token)
            index = self._campaign_index
            if index is None:
                raise AccessDenied()
            if type(limit) is not int or not 1 <= limit <= _CAMPAIGN_PAGE_LIMIT:
                return _error_response(400, "invalid_limit", "Limit must be between 1 and 50")
            if cursor is not None and (not isinstance(cursor, str) or not _PUBLIC_REF.fullmatch(cursor)):
                return _error_response(400, "invalid_cursor", "Campaign cursor unavailable")
            eligible = self._authorized_campaigns(index, token, principal)
            items = []
            start = cursor is None
            for public_id, campaign_id in sorted(eligible.items()):
                label = index.label(campaign_id)
                if label is None:
                    continue
                if start:
                    items.append(label.public(public_id))
                    if len(items) > limit:
                        break
                elif cursor == self._campaign_reference("campaign-cursor", principal, public_id):
                    start = True
            if not start:
                return _error_response(400, "invalid_cursor", "Campaign cursor unavailable")
            next_cursor = None
            if len(items) > limit:
                next_cursor = self._campaign_reference("campaign-cursor", principal, str(items[limit - 1]["campaign_id"]))
            return ApiResponse(API_VERSION, 200, True, {"items": items[:limit], "next_cursor": next_cursor})
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def get_campaign_summary(self, headers: Mapping[str, str], *, campaign_id: str) -> ApiResponse:
        """Return one explicitly player-visible campaign projection."""
        try:
            self._check_transport(headers)
            token = _extract_bearer_token(headers)
            principal = self._auth.principal(token)
            index = self._campaign_index
            if index is None or not isinstance(campaign_id, str) or not _PUBLIC_REF.fullmatch(campaign_id):
                raise AccessDenied()
            internal_id = self._authorized_campaigns(index, token, principal).get(campaign_id)
            if internal_id is None:
                raise AccessDenied()
            label = index.label(internal_id)
            if label is None:
                raise AccessDenied()
            party = []
            for member in index.party(internal_id):
                actor_id = self._campaign_reference("campaign-actor", principal, internal_id, member.actor_id)
                visible = member.public(actor_id)
                if visible is not None:
                    party.append(visible)
            access = self._auth.authorize(token, internal_id, Operation.PLAYER_READ)
            if access.principal_id != principal:
                raise AccessDenied()
            checkpoint = self._player_checkpoint(internal_id) if self._player_checkpoint else None
            resume: dict[str, Any] = {}
            if checkpoint is not None:
                resume["opening_checkpoint"] = checkpoint.project(revision=0, encounter_active=False)
                with self._repo.transaction() as tx:
                    events = tx.events(internal_id)
                if self._disclose_checkpoint_revision:
                    # The last committed sequence is the revision of this same event snapshot.
                    resume["current_revision"] = events[-1].sequence if events else 0
                latest = next((event for event in reversed(events)
                               if event.event_type == CONTINUITY_UPDATE
                               and event.visibility == Visibility.PUBLIC), None)
                resume["latest_narrative_update"] = None if latest is None else {"text": latest.payload["text"]}
                if self._next_player_command is not None:
                    command = self._next_player_command(internal_id, events)
                    resume["next_player_command"] = None if command is None else command.to_mapping()
            return ApiResponse(API_VERSION, 200, True, {
                **label.public(campaign_id), "schema_version": 1, "party": party,
                **resume,
            })
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def _check_transport(self, headers: Mapping[str, str]) -> None:
        if self._require_tls:
            proto = (headers.get("x-forwarded-proto") or headers.get("X-Forwarded-Proto") or "").lower()
            if proto != "https":
                raise AccessDenied()

    def issue_runtime_check(self, headers: Mapping[str, str], raw_body: bytes | str) -> ApiResponse:
        """Opt-in GM issuance of one public check, without drawing or advancing state."""
        try:
            self._check_transport(headers)
            grants, policy_for = self._runtime_grants, self._runtime_check_policy
            if grants is None or policy_for is None:
                raise AccessDenied()
            token = _extract_bearer_token(headers)
            body = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
            if len(body) > self._max_request_bytes:
                return _error_response(413, "payload_too_large", "Request exceeds maximum allowed size")

            def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate JSON field")
                    result[key] = value
                return result

            payload = json.loads(body.decode("utf-8"), object_pairs_hook=unique_pairs)
            if (not isinstance(payload, dict) or payload.keys() != {
                    "api_version", "command", "dc", "modifier", "cost",
            } or payload["api_version"] != API_VERSION):
                return _error_response(400, "invalid_request", "Invalid runtime check declaration")
            command = Command.from_mapping(payload["command"])
            auth = self._auth.authorize(token, command.campaign_id, Operation.GM_WRITE,
                                        actor_id=command.actor_id)
            policy = policy_for(command.campaign_id, command.actor_id)
            if policy is None:
                raise AccessDenied()
            self._auth.verify_grant_owner(command.campaign_id, policy.owner_id, command.actor_id)
            grants.issue_runtime(command, policy, auth.command_access(command),
                                 dc=payload["dc"], modifier=payload["modifier"], cost=payload["cost"])
            return ApiResponse(API_VERSION, 200, True, {"status": "issued"})
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except ContractError as exc:
            if exc.code is ErrorCode.FORBIDDEN:
                return _error_response(403, "access_denied", "Campaign access unavailable")
            status = 409 if exc.code in (
                ErrorCode.STALE_REVISION, ErrorCode.ACTION_CONFLICT, ErrorCode.REQUEST_CONFLICT,
            ) else 400
            return _error_response(status, str(exc.code), str(exc))
        except (ValueError, TypeError, RecursionError):
            return _error_response(400, "invalid_request", "Malformed request payload")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def get_current_runtime_check(
        self, headers: Mapping[str, str], *, campaign_id: str, actor_id: str | None = None,
    ) -> ApiResponse:
        """Discover a public declaration as GM or its authorized player.

        Player discovery deliberately withholds revision-bearing commands in
        campaigns containing secret events. No adjudication fields are returned.
        """
        try:
            self._check_transport(headers)
            grants, policy_for = self._runtime_grants, self._runtime_check_policy
            if grants is None or policy_for is None:
                raise AccessDenied()
            token = _extract_bearer_token(headers)
            access = self._auth.authorize(
                token, campaign_id, Operation.GM_READ if actor_id is None else Operation.ACTOR_WRITE,
                actor_id=actor_id,
            )
            if actor_id is None:
                # The current grant and revision must describe the same campaign snapshot.
                with self._repo.transaction() as tx:
                    payload = tx.current_runtime_grant(campaign_id)
                    revision = tx.campaign_revision(campaign_id)
                command = Command.from_mapping(payload["command"]) if payload is not None else None
                return ApiResponse(API_VERSION, 200, True, {
                    "command": command.to_mapping() if command is not None else None, "revision": revision,
                })
            command = grants.current_runtime(campaign_id, public_only=True)
            if command is not None and actor_id is not None:
                if command.actor_id != actor_id:
                    command = None
                else:
                    policy = policy_for(campaign_id, actor_id)
                    slot = grants.lookup(command)
                    if (policy is None or slot is None or slot.owner_id != access.principal_id
                            or policy.owner_id != access.principal_id):
                        command = None
            return ApiResponse(API_VERSION, 200, True, {
                "command": command.to_mapping() if command is not None else None,
            })
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def submit_command(self, headers: Mapping[str, str], raw_body: bytes | str) -> ApiResponse:
        """Validate, authorize, and execute a typed command with stable idempotency."""
        try:
            self._check_transport(headers)
            body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
            if len(body_bytes) > self._max_request_bytes:
                return _error_response(413, "payload_too_large", "Request exceeds maximum allowed size")

            payload = json.loads(body_bytes.decode("utf-8"))
            if not isinstance(payload, dict):
                return _error_response(400, "invalid_request", "Request body must be a JSON object")

            if payload.get("api_version") != API_VERSION:
                return _error_response(400, "unsupported_api_version", f"Expected api_version '{API_VERSION}'")

            cmd_data = payload.get("command")
            if not isinstance(cmd_data, dict):
                return _error_response(400, "invalid_command", "Missing or invalid 'command' object")

            command = Command.from_mapping(cmd_data)
            token = _extract_bearer_token(headers)
            op = Operation.GM_WRITE if command.visibility is Visibility.SECRET else Operation.ACTOR_WRITE
            auth = self._auth.authorize(
                token,
                command.campaign_id,
                op,
                actor_id=command.actor_id,
            )
            access = auth.command_access(command)
            result = self._commands.execute(command, access=access)
            if (
                (self._next_player_command is not None or self._runtime_grants is not None)
                and command.action == "pf2e.check"
                and command.visibility is Visibility.PUBLIC and result.get("status") == "committed"
            ):
                try:
                    view = self._public_view(headers, command.campaign_id)
                    public_receipt_id = view.public_check_receipt_id(command)
                except Exception:
                    # The command already committed. Receipt disclosure is separately authorized.
                    return ApiResponse(API_VERSION, 200, True, {"result": {"status": "committed"}})
                if public_receipt_id is not None:
                    result = {**result, "public_receipt_id": public_receipt_id}
            return ApiResponse(
                api_version=API_VERSION,
                status_code=200,
                ok=True,
                data={"result": result},
            )
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except ContractError as exc:
            if exc.code is ErrorCode.FORBIDDEN:
                return _error_response(403, "access_denied", "Campaign access unavailable")
            status = 409 if exc.code in (
                ErrorCode.STALE_REVISION, ErrorCode.ACTION_CONFLICT, ErrorCode.REQUEST_CONFLICT,
            ) else 400
            return _error_response(status, str(exc.code), str(exc))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            return _error_response(400, "invalid_request", "Malformed request payload")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def get_command_status(
        self,
        headers: Mapping[str, str],
        *,
        campaign_id: str,
        request_id: str,
    ) -> ApiResponse:
        """Look up committed command status by stable request_id after timeout."""
        try:
            self._check_transport(headers)
            token = _extract_bearer_token(headers)
            self._auth.authorize(
                token,
                campaign_id,
                Operation.GM_READ,
            )
            record = self._repo.get_idempotency_record(campaign_id, request_id)
            if record is None:
                return _error_response(404, "not_found", "Command status not found")
            return ApiResponse(
                api_version=API_VERSION,
                status_code=200,
                ok=True,
                data={
                    "campaign_id": campaign_id,
                    "request_id": request_id,
                    "status": "committed",
                    "result": record,
                },
            )
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def get_action_status(
        self,
        headers: Mapping[str, str],
        *,
        campaign_id: str,
        actor_id: str,
        action_id: str,
    ) -> ApiResponse:
        """Confirm a public committed action for an actor the caller controls."""
        try:
            self._check_transport(headers)
            token = _extract_bearer_token(headers)
            self._auth.authorize(token, campaign_id, Operation.ACTOR_WRITE, actor_id=actor_id)
            with self._repo.transaction() as tx:
                found = any(
                    event.actor_id == actor_id
                    and event.visibility == Visibility.PUBLIC
                    and event.payload.get("action_id") == action_id
                    for event in tx.events(campaign_id)
                )
            if not found:
                return _error_response(404, "not_found", "Action status not found")
            return ApiResponse(API_VERSION, 200, True, {"status": "committed", "action_id": action_id})
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def _public_view(self, headers: Mapping[str, str], campaign_id: str) -> CampaignViews:
        token = _extract_bearer_token(headers)
        auth = self._auth.authorize(token, campaign_id, Operation.PLAYER_READ)
        with self._repo.transaction() as tx:
            events = tx.events(campaign_id)
        return CampaignViews(auth.view_access(), events, public_id_key=self._public_id_key)

    def get_public_receipt(
        self, headers: Mapping[str, str], *, campaign_id: str, receipt_id: str,
    ) -> ApiResponse:
        """Confirm a public receipt via its opaque ID, within the caller's campaign."""
        try:
            self._check_transport(headers)
            token = _extract_bearer_token(headers)
            access = self._auth.authorize(token, campaign_id, Operation.PLAYER_READ)
            with self._repo.transaction() as tx:
                view = CampaignViews(access.view_access(), tx.events(campaign_id), public_id_key=self._public_id_key)
                receipt = view.public_receipt(receipt_id, lambda key: tx.receipt(campaign_id, key))
            return ApiResponse(API_VERSION, 200, True, receipt)
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except ProjectionError:
            return _error_response(404, "not_found", "Receipt not found")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")

    def list_events(
        self,
        headers: Mapping[str, str],
        *,
        campaign_id: str,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ApiResponse:
        """Use an opaque public projection cursor that cannot reveal hidden events."""
        try:
            self._check_transport(headers)
            if cursor is not None and not isinstance(cursor, str):
                return _error_response(400, "invalid_cursor", "Cursor must be a visible event ID")
            if type(limit) is not int or not 1 <= limit <= MAX_PAGE_LIMIT:
                return _error_response(400, "invalid_limit", f"Limit must be between 1 and {MAX_PAGE_LIMIT}")
            view = self._public_view(headers, campaign_id)
            page = view.public_events(after=cursor, limit=limit)
            return ApiResponse(API_VERSION, 200, True, {
                "items": page["events"], "next_cursor": page["next_cursor"], "limit": limit,
            })
        except AccessDenied:
            return _error_response(403, "access_denied", "Campaign access unavailable")
        except ProjectionError:
            return _error_response(400, "invalid_cursor", "Campaign view or cursor unavailable")
        except Exception:
            return _error_response(500, "internal_error", "Internal service error")
