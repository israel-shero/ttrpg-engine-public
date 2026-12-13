"""Synthetic staging MCP gateway and localhost rehearsal entrypoint."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from ttrpg_engine.api import MAX_REQUEST_BYTES, GrantedCheckExecutor, ServiceAPI
from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService
from ttrpg_engine.commands.grants import DurableCheckGrants
from ttrpg_engine.continuity.updates import ACTION, VERSION, record_update
from ttrpg_engine.contracts import Command, ContractError, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.integrations.mcp import McpAdapter, McpError, McpProtocol, McpSession
from ttrpg_engine.integrations.mcp.__main__ import (
    CAMPAIGN_ID,
    GRANT,
    PRINCIPAL_ID,
    _LocalDirectory,
    _projection_key,
)
from ttrpg_engine.integrations.mcp.protocol import (
    INVALID_PARAMS,
    PARSE_ERROR,
    JsonRpcRequest,
    JsonRpcResponse,
    ProtocolError,
)
from ttrpg_engine.integrations.mcp.stdio import SUPPORTED_VERSIONS
from ttrpg_engine.migration.player_checkpoint import ReviewedPlayerCheckpoint
from ttrpg_engine.operations.health import HealthStatus, check_health, check_readiness
from ttrpg_engine.operations.staging_backup import DATABASE, PROJECTION_KEY, validate_fixture_database
from ttrpg_engine.operations.staging_campaigns import StagingCampaignDirectory
from ttrpg_engine.operations.staging_rehearsal import CAMPAIGN as REHEARSAL_CAMPAIGN
from ttrpg_engine.operations.staging_rehearsal import GM, StagingRehearsal, _command
from ttrpg_engine.projections.campaigns import CampaignLabel, PartyMember
from ttrpg_engine.security import CampaignAuthorization, Membership
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError
from ttrpg_engine.storage.postgres import PostgresRepository

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_HOST = re.compile(r"[a-z0-9.-]+(?::[0-9]{1,5})?")
_LOOPBACK = frozenset({"127.0.0.1", "::1"})
_NARRATION = "record_expedition_narration"
_ISSUE_CHECK = "issue_expedition_reviewed_check"
_FOLLOWUP_COMMAND = _command(
    "expedition-followup", "pf2e.check", 2, campaign=CAMPAIGN_ID, actor=GRANT.actor_id,
    visibility=Visibility.PUBLIC,
)
_FOLLOWUP_GRANT = replace(
    GRANT, action_id=_FOLLOWUP_COMMAND.action_id, intent_id=_FOLLOWUP_COMMAND.intent_id,
    expected_revision=_FOLLOWUP_COMMAND.expected_revision, action_budget=2,
)
_REVIEWED_COMMAND = _command(
    "expedition-reviewed-check", "pf2e.check", 3, campaign=CAMPAIGN_ID, actor=GRANT.actor_id,
    visibility=Visibility.PUBLIC,
)
_REVIEWED_SLOT = replace(
    GRANT, action_id=_REVIEWED_COMMAND.action_id, intent_id=_REVIEWED_COMMAND.intent_id,
    expected_revision=_REVIEWED_COMMAND.expected_revision, action_budget=3,
)
_ISSUE_CHECK_TOOL = {
    "name": _ISSUE_CHECK,
    "description": "Issue the fixed reviewed check for the synthetic Practice Expedition at revision 3.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"idempotentHint": True},
}
_NARRATION_TOOL = {
    "name": _NARRATION,
    "description": "Record reviewed player-facing narration for the synthetic expedition check.",
    "inputSchema": {
        "type": "object", "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 2000}},
        "required": ["text"], "additionalProperties": False,
    },
    "annotations": {"idempotentHint": True},
}


def _record_expedition_narration(
    repository: SQLiteRepository | PostgresRepository, arguments: dict[str, Any],
) -> dict[str, Any]:
    if arguments.keys() != {"text"} or not isinstance(arguments["text"], str):
        raise ProtocolError(INVALID_PARAMS, "Expected narrative text")
    with repository.transaction() as tx:
        receipt = next((event.receipt_id for event in tx.events(CAMPAIGN_ID)
                        if event.sequence == 1 and event.payload.get("action_id") == GRANT.action_id), None)
    if receipt is None:
        raise McpError("not_found", "Complete the expedition check before recording narration")
    command = _command(
        "expedition-narration", ACTION, 1, campaign=CAMPAIGN_ID, actor=GM, rules=VERSION,
        visibility=Visibility.PUBLIC, text=arguments["text"], source_receipt=receipt,
    )
    try:
        result = record_update(repository, command, ActorAccess(CAMPAIGN_ID, GM, Role.TRUSTED_GM))
    except ContractError as error:
        raise McpError(str(error.code), "Expedition narration could not commit") from error
    return {"status": result["status"], "revision": result["revision"]}


def _expedition_narrated(events: tuple[EventEnvelope, ...]) -> bool:
    return (
        len(events) >= 2 and events[0].payload.get("action_id") == GRANT.action_id
        and events[1].event_type == ACTION and events[1].visibility == Visibility.PUBLIC
        and events[1].causation_id == events[0].event_id
    )


def _next_expedition_command(campaign_id: str, events: tuple[EventEnvelope, ...]) -> Command | None:
    if campaign_id == CAMPAIGN_ID and len(events) == 2 and _expedition_narrated(events):
        return _FOLLOWUP_COMMAND
    return None


def _send(
    respond: StartResponse, status: HTTPStatus, payload: dict[str, Any] | None = None,
    extra: tuple[tuple[str, str], ...] = (),
) -> list[bytes]:
    body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = [("Cache-Control", "no-store"), ("Content-Length", str(len(body)))]
    if payload is not None:
        headers.append(("Content-Type", "application/json"))
    respond(f"{status.value} {status.phrase}", [*headers, *extra])
    return [body]


class _Gateway:
    def __init__(
        self, repository: SQLiteRepository | PostgresRepository, bind: Callable[[bool], McpProtocol], *,
        token: str, host: str, require_https: bool, operator_token: str | None,
        campaign_id: str = CAMPAIGN_ID,
    ) -> None:
        self._repository = repository
        self._campaign_id = campaign_id
        self._bind = bind
        self._authorization = f"Bearer {token}".encode()
        self._operator_authorization = f"Bearer {operator_token}".encode() if operator_token else None
        self._host = host
        self._require_https = require_https

    def __call__(self, environ: WSGIEnvironment, respond: StartResponse) -> list[bytes]:
        local_http = not self._require_https and environ.get("REMOTE_ADDR") in _LOOPBACK
        if (environ.get("HTTP_HOST", "").lower() != self._host or "HTTP_ORIGIN" in environ
                or (environ.get("wsgi.url_scheme") != "https" and not local_http)):
            return _send(respond, HTTPStatus.FORBIDDEN, {"error": "Access denied"})

        path, method = environ.get("PATH_INFO"), environ.get("REQUEST_METHOD")
        if method == "GET" and path == "/health":
            return _send(respond, HTTPStatus.OK, {"status": check_health().status})
        if method == "GET" and path == "/ready":
            state = check_readiness(self._repository, campaign_id=self._campaign_id)
            status = HTTPStatus.OK if state.status is HealthStatus.OK else HTTPStatus.SERVICE_UNAVAILABLE
            return _send(respond, status, {"status": state.status})
        if path != "/mcp":
            return _send(respond, HTTPStatus.NOT_FOUND, {"error": "Not found"})

        presented = environ.get("HTTP_AUTHORIZATION", "").encode("utf-8")
        operator = (self._operator_authorization is not None
                    and secrets.compare_digest(self._operator_authorization, presented))
        if not secrets.compare_digest(self._authorization, presented) and not operator:
            return _send(respond, HTTPStatus.UNAUTHORIZED, {"error": "Authentication required"}, (
                ("WWW-Authenticate", "Bearer"),
            ))
        if method != "POST":
            return _send(respond, HTTPStatus.METHOD_NOT_ALLOWED, None, (("Allow", "POST"),))
        return self._post(environ, respond, operator)

    def _post(self, environ: WSGIEnvironment, respond: StartResponse, operator: bool) -> list[bytes]:
        if "HTTP_TRANSFER_ENCODING" in environ:
            return _send(respond, HTTPStatus.BAD_REQUEST, {"error": "Transfer encoding is unsupported"})
        version = environ.get("HTTP_MCP_PROTOCOL_VERSION", SUPPORTED_VERSIONS[-1])
        if version not in SUPPORTED_VERSIONS:
            return _send(respond, HTTPStatus.BAD_REQUEST, {"error": "Unsupported MCP protocol version"})
        media = environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower()
        if media != "application/json":
            return _send(respond, HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Expected JSON"})
        try:
            size = int(environ.get("CONTENT_LENGTH", ""))
        except ValueError:
            size = 0
        if size < 1:
            return _send(respond, HTTPStatus.BAD_REQUEST, {"error": "Expected a nonempty request body"})
        if size > MAX_REQUEST_BYTES:
            return _send(respond, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "MCP frame too large"})

        try:
            body = environ["wsgi.input"].read(size)
        except OSError:
            return _send(respond, HTTPStatus.BAD_REQUEST, {"error": "Incomplete request body"})
        if len(body) != size:
            return _send(respond, HTTPStatus.BAD_REQUEST, {"error": "Incomplete request body"})
        try:
            request = JsonRpcRequest.from_json(body.decode())
        except UnicodeDecodeError:
            response = JsonRpcResponse.make_error(PARSE_ERROR, "Invalid UTF-8")
        except ProtocolError as error:
            response = JsonRpcResponse.make_error(error.code, error.message)
        else:
            if request.id is None:
                # No notification can cause a tool invocation.
                return _send(respond, HTTPStatus.ACCEPTED)
            response = self._request(request, operator)
        return _send(respond, HTTPStatus.OK, response.to_dict() | {"id": response.id})

    def _request(self, request: JsonRpcRequest, operator: bool) -> JsonRpcResponse:
        if request.method == "initialize":
            requested = request.params.get("protocolVersion")
            if not isinstance(requested, str) or not requested:
                return JsonRpcResponse.make_error(INVALID_PARAMS, "Invalid initialization", request.id)
            return JsonRpcResponse.success({
                "protocolVersion": requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ttrpg-engine-synthetic-staging", "version": "0.1.0"},
            }, request.id)
        if request.method == "ping":
            return JsonRpcResponse.success({}, request.id)
        return self._bind(operator).dispatch(request)


def create_application(
    data_dir: Path, *, gateway_token: str, allowed_host: str, require_https: bool = True,
) -> WSGIApplication:
    """Build the isolated rehearsal fixture with a scoped gateway bearer."""
    host = allowed_host.lower()
    if not _TOKEN.fullmatch(gateway_token) or not _HOST.fullmatch(host):
        raise ValueError("invalid staging gateway token or host")
    if not require_https and host.split(":", 1)[0] != "127.0.0.1":
        raise ValueError("plain HTTP rehearsal requires a loopback host")
    data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    database = data_dir / DATABASE
    if database.is_symlink() or (data_dir / PROJECTION_KEY).is_symlink():
        raise ValueError("staging fixture files must not be symlinks")
    if database.exists():
        validate_fixture_database(database)
    repository = SQLiteRepository(database)
    with repository.transaction() as transaction:
        try:
            transaction.campaign_revision(CAMPAIGN_ID)
        except StorageError:
            transaction.create_campaign(CAMPAIGN_ID)
    return build_gateway(
        repository, _projection_key(data_dir), gateway_token=gateway_token,
        allowed_host=host, require_https=require_https,
    )


@dataclass(frozen=True, slots=True)
class CheckpointSession:
    membership: Membership
    label: CampaignLabel
    party: tuple[PartyMember, ...]
    checkpoint: ReviewedPlayerCheckpoint
    reviewed_commands: tuple[Command, ...]


def build_checkpoint_gateway(
    repository: SQLiteRepository | PostgresRepository, key: bytes, *,
    gateway_token: str, allowed_host: str, config: CheckpointSession,
) -> WSGIApplication:
    """Serve one separately authenticated synthetic campaign from reviewed inputs."""
    member = config.membership
    campaign_id = member.campaign_id
    commands = config.reviewed_commands
    host = allowed_host.lower()
    if (
        not campaign_id.startswith("synthetic-") or campaign_id == CAMPAIGN_ID
        or member.role is not Role.PLAYER or not commands or len(key) != 32
        or not _TOKEN.fullmatch(gateway_token) or not _HOST.fullmatch(host)
        or any(
            command.expected_revision != revision or command.campaign_id != campaign_id
            or command.actor_id not in member.actor_ids or command.visibility is not Visibility.PUBLIC
            or command.action != "pf2e.check"
            for revision, command in enumerate(commands)
        )
        or any(len(set(identities)) != len(commands) for identities in (
            (command.action_id for command in commands),
            (command.intent_id for command in commands),
            (command.request_id for command in commands),
        ))
    ):
        raise ValueError("invalid synthetic checkpoint session configuration")
    with repository.transaction() as tx:
        tx.campaign_revision(campaign_id)
    grants = DurableCheckGrants(repository)
    auth_key = secrets.token_bytes(32)
    def reviewed_grant(candidate: Command) -> ActionSlot | None:
        if candidate not in commands:
            return None
        slot = grants.lookup(candidate)
        return slot if slot is not None and slot.owner_id == member.principal_id else None

    executor = GrantedCheckExecutor(CommandService(cast(SQLiteRepository, repository)), reviewed_grant)

    class Directory(_LocalDirectory):
        def membership(self, requested_campaign: str, principal_id: str) -> Membership | None:
            if (requested_campaign, principal_id) == (campaign_id, member.principal_id):
                return member
            return None

        def campaign_ids(self, principal_id: str) -> tuple[str, ...]:
            return (campaign_id,) if principal_id == member.principal_id else ()

        def label(self, requested_campaign: str) -> CampaignLabel | None:
            return config.label if requested_campaign == campaign_id else None

        def party(self, requested_campaign: str) -> tuple[PartyMember, ...]:
            return config.party if requested_campaign == campaign_id else ()

    def next_command(requested_campaign: str, events: tuple[EventEnvelope, ...]) -> Command | None:
        revision = events[-1].sequence if events else 0
        if requested_campaign != campaign_id or revision >= len(commands):
            return None
        command = commands[revision]
        return command if reviewed_grant(command) is not None else None

    def bind(_operator: bool) -> McpProtocol:
        directory = Directory()
        auth = CampaignAuthorization(directory, token_key=auth_key)
        token, directory.active = auth.issue(member.principal_id)
        service = ServiceAPI(
            auth=auth, command_service=executor, repository=repository, require_tls=False, public_id_key=key,
            campaign_index=directory,
            player_checkpoint=lambda requested_campaign: config.checkpoint if requested_campaign == campaign_id else None,
            next_player_command=next_command,
            disclose_checkpoint_revision=True,
        )
        return McpAdapter(service).protocol(McpSession(campaign_id, {"Authorization": f"Bearer {token}"}))

    return _Gateway(repository, bind, token=gateway_token, host=host, require_https=True,
                    operator_token=None, campaign_id=campaign_id)


def build_gateway(
    repository: SQLiteRepository | PostgresRepository, key: bytes, *, gateway_token: str,
    allowed_host: str, require_https: bool = True, campaign_discovery: bool = False,
    rehearsal_operator_token: str | None = None,
) -> WSGIApplication:
    host = allowed_host.lower()
    if len(key) != 32 or not _TOKEN.fullmatch(gateway_token) or not _HOST.fullmatch(host):
        raise ValueError("invalid staging gateway configuration")
    if not require_https and host.split(":", 1)[0] != "127.0.0.1":
        raise ValueError("plain HTTP rehearsal requires a loopback host")
    rehearsals: list[StagingRehearsal] = []
    if rehearsal_operator_token is not None:
        if (not _TOKEN.fullmatch(rehearsal_operator_token)
                or secrets.compare_digest(gateway_token, rehearsal_operator_token)):
            raise ValueError("rehearsal requires a separate operator token")
        with repository.transaction() as tx:
            tx.campaign_revision(REHEARSAL_CAMPAIGN)
        rehearsals.append(StagingRehearsal(repository, key))
    by_tool = {name: rehearsal for rehearsal in rehearsals
               for name in (rehearsal.state_tool, rehearsal.advance_tool)}
    auth_key = secrets.token_bytes(32)
    durable_grants = DurableCheckGrants(repository)

    def next_command(campaign_id: str, events: tuple[EventEnvelope, ...]) -> Command | None:
        if (campaign_id == CAMPAIGN_ID and len(events) == _REVIEWED_COMMAND.expected_revision
                and durable_grants.lookup(_REVIEWED_COMMAND) is not None):
            return _REVIEWED_COMMAND
        return _next_expedition_command(campaign_id, events)

    def grant(command: Command) -> ActionSlot | None:
        if command.action_id == GRANT.action_id:
            return GRANT
        if campaign_discovery and command == _FOLLOWUP_COMMAND:
            with repository.transaction() as tx:
                if _expedition_narrated(tx.events(CAMPAIGN_ID)):
                    return _FOLLOWUP_GRANT
        return durable_grants.lookup(command) if campaign_discovery else None

    executor = GrantedCheckExecutor(
        # Both repositories implement the same command transaction methods.
        CommandService(cast(SQLiteRepository, repository)),
        grant,
    )

    def bind(operator: bool) -> McpProtocol:
        # Per-request sessions avoid mixing bearer state between concurrent callers.
        index = StagingCampaignDirectory() if campaign_discovery else None
        directory = index if index is not None else _LocalDirectory()
        auth = CampaignAuthorization(directory, token_key=auth_key)
        token, directory.active = auth.issue(PRINCIPAL_ID)
        # The request scheme was checked at the gateway. The service sees a
        # server-issued session and the checked, synthetic campaign only.
        service = ServiceAPI(
            auth=auth, command_service=executor, repository=repository, require_tls=False, public_id_key=key,
            campaign_index=index,
            player_checkpoint=index.player_checkpoint if index is not None else None,
            next_player_command=next_command if index is not None else None,
        )
        adapter = McpAdapter(service)
        session = McpSession(CAMPAIGN_ID, {"Authorization": f"Bearer {token}"})
        if not rehearsals:
            return adapter.protocol(session)
        extra_tools = tuple(tool for rehearsal in rehearsals for tool in rehearsal.tools(operator))
        if operator and campaign_discovery:
            extra_tools += (_NARRATION_TOOL, _ISSUE_CHECK_TOOL)

        def call_extra(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == _NARRATION and operator and campaign_discovery:
                return _record_expedition_narration(repository, args)
            if name == _ISSUE_CHECK and operator and campaign_discovery:
                if args:
                    raise ProtocolError(INVALID_PARAMS, "Grant inputs are server-owned")
                try:
                    durable_grants.issue(
                        _REVIEWED_COMMAND, _REVIEWED_SLOT, ActorAccess(CAMPAIGN_ID, GM, Role.TRUSTED_GM),
                    )
                except ContractError as error:
                    raise McpError(str(error.code), "Expedition grant could not be issued") from error
                return {"status": "issued", "expected_revision": _REVIEWED_COMMAND.expected_revision}
            return by_tool[name].call(name, args, operator)

        return adapter.protocol(
            session, extra_tools=extra_tools, call_extra=call_extra,
            include_standard_tools=not operator,
        )

    return _Gateway(repository, bind, token=gateway_token, host=host, require_https=require_https,
                    operator_token=rehearsal_operator_token)


class _QuietRequestHandler(WSGIRequestHandler):
    def setup(self) -> None:
        self.request.settimeout(10)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    try:
        with WSGIServer(("127.0.0.1", args.port), _QuietRequestHandler) as server:
            host = f"127.0.0.1:{server.server_port}"
            server.set_app(create_application(
                args.data_dir, gateway_token=os.environ.get("TTRPG_STAGING_GATEWAY_TOKEN", ""),
                allowed_host=host, require_https=False,
            ))
            print(f"http://{host}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, StorageError, sqlite3.Error):
        print("Could not start the synthetic staging rehearsal", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
