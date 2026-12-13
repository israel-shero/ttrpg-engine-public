"""Opt-in synthetic PF2e Remaster session over the staging MCP transport."""
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable
from typing import Any, cast
from wsgiref.types import WSGIApplication

from ttrpg_engine.api import API_VERSION, ApiResponse, GrantedCheckExecutor, ServiceAPI
from ttrpg_engine.combat.runtime_encounter import RuntimeEncounterService
from ttrpg_engine.commands import CommandService
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import IDENTIFIER, Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.integrations.mcp import McpAdapter, McpError, McpProtocol, McpSession
from ttrpg_engine.integrations.mcp.__main__ import _LocalDirectory
from ttrpg_engine.integrations.mcp.protocol import INVALID_PARAMS, ProtocolError
from ttrpg_engine.operations.staging import _Gateway, _HOST, _TOKEN
from ttrpg_engine.operations.staging_rehearsal import _command
from ttrpg_engine.projections.encounters import project_encounter
from ttrpg_engine.security import AccessDenied, CampaignAuthorization, Membership, Operation
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository

CAMPAIGN = "synthetic-runtime-gm"
ACTOR = "runtime-scout"
PLAYER = "runtime-player"
GM = "runtime-gm"
_POLICY = RuntimeCheckPolicy(PLAYER, frozenset({"trail", "crossing", "ruins"}), frozenset({4}), 6)
_DISCOVER = {
    "name": "get_current_check", "description": "Read the outstanding public exploration declaration.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}
_ISSUE = {
    "name": "issue_exploration_check",
    "description": "Grant one public check. Use a fresh decision ID per choice and retain it for retries.",
    "inputSchema": {"type": "object", "additionalProperties": False,
                    "properties": {"decision": {"type": "string", "maxLength": 100},
                                   "revision": {"type": "integer", "minimum": 0},
                                   "target": {"type": "string", "enum": sorted(t for t in _POLICY.targets if t)},
                                   "dc": {"type": "integer", "minimum": 0, "maximum": 40}},
                    "required": ["decision", "revision", "target", "dc"]},
}


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties,
                        "required": list(properties), "additionalProperties": False},
    }


_ENCOUNTER_VIEW = _tool("get_encounter", "Read your authorized encounter state and opaque action window.", {})
_HANDLE_VIEW = _tool("get_exploration_grant", "Read the outstanding authorized exploration choice.", {})
_HANDLE_RESOLVE = _tool("resolve_exploration_grant", "Resolve an exact issued exploration grant.",
                        {"handle": {"type": "string", "maxLength": 193}})
_ENCOUNTER_ACTIONS = {
    "start_encounter": "start", "advance_encounter": "advance", "conclude_encounter": "conclude",
    "encounter_stride": "stride", "encounter_step": "step", "encounter_strike": "strike",
}
_CONTROL = frozenset({"start", "advance", "conclude"})


def _encounter_tools(operator: bool) -> tuple[dict[str, Any], ...]:
    tools = [_ENCOUNTER_VIEW]
    for name, action in _ENCOUNTER_ACTIONS.items():
        if not operator and action in _CONTROL:
            continue
        properties: dict[str, Any] = {
            "request_id": {"type": "string", "maxLength": 128},
            "window": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        }
        if action in ("stride", "step"):
            properties["path"] = {"type": "array", "minItems": 2, "maxItems": 100,
                                  "items": {"type": "array", "minItems": 2, "maxItems": 2,
                                            "items": {"type": "integer"}}}
        tools.append(_tool(name, f"Commit authorized {action}; reuse exact arguments after a timeout.", properties))
    return tuple(tools)


def _grant_handle(key: bytes, command: Command) -> str:
    # Public decision identity is a locator, not authorization. The MAC
    # binds the exact immutable command, campaign, actor and fixed owner.
    binding = json.dumps(["runtime-exploration-grant-v1", PLAYER, command.to_mapping()],
                         sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return command.action_id + "/" + hmac.digest(key, binding, "sha256").hex()


def _denied() -> McpError:
    return McpError("access_denied", "Campaign access unavailable")


def _conflict() -> McpError:
    return McpError("action_conflict", "Encounter or exploration action unavailable")


class _Directory(_LocalDirectory):
    def membership(self, campaign_id: str, principal_id: str) -> Membership | None:
        if campaign_id != CAMPAIGN or principal_id not in (PLAYER, GM):
            return None
        role = Role.TRUSTED_GM if principal_id == GM else Role.PLAYER
        return Membership(CAMPAIGN, principal_id, role, frozenset({ACTOR}))


def _result(response: ApiResponse) -> dict[str, Any]:
    if not response.ok:
        assert response.error is not None
        raise McpError(response.error.code, response.error.message, response.status_code >= 500)
    return dict(response.data)


def build_runtime_gateway(
    repository: SQLiteRepository | PostgresRepository, key: bytes, *,
    player_token: str, operator_token: str, allowed_host: str, require_https: bool = True,
    clock: Callable[[], float] = time.time,
) -> WSGIApplication:
    """Bind two distinct bearers to one pre-created synthetic campaign."""
    host = allowed_host.lower()
    if (len(key) != 32 or not _HOST.fullmatch(host) or not _TOKEN.fullmatch(player_token)
            or not _TOKEN.fullmatch(operator_token) or secrets.compare_digest(player_token, operator_token)):
        raise ValueError("invalid runtime gateway configuration")
    if not require_https and host.split(":", 1)[0] != "127.0.0.1":
        raise ValueError("plain HTTP requires loopback")
    with repository.transaction() as tx:
        tx.campaign_revision(CAMPAIGN)
    grants = DurableCheckGrants(repository)
    executor = GrantedCheckExecutor(CommandService(cast(SQLiteRepository, repository)), grants.lookup)
    auth_key = secrets.token_bytes(32)

    def bind(operator: bool) -> McpProtocol:
        directory = _Directory()
        auth = CampaignAuthorization(directory, token_key=auth_key)
        token, directory.active = auth.issue(GM if operator else PLAYER)
        headers = {"Authorization": f"Bearer {token}"}
        service = ServiceAPI(auth=auth, repository=repository, command_service=executor,
                             require_tls=False, public_id_key=key, runtime_grants=grants,
                             runtime_check_policy=lambda c, a: _POLICY if (c, a) == (CAMPAIGN, ACTOR) else None)
        adapter = McpAdapter(service)
        encounter = RuntimeEncounterService(repository, auth, campaign_id=CAMPAIGN,
                                            window_key=key, clock=clock)
        session = McpSession(CAMPAIGN, headers)

        def player_access() -> None:
            access = auth.authorize(token, CAMPAIGN, Operation.ACTOR_WRITE, actor_id=ACTOR)
            if access.principal_id != PLAYER:
                raise AccessDenied()

        def granted(payload: Any) -> Command:
            if (not isinstance(payload, dict) or payload.get("runtime_issuer") != GM
                    or payload.get("slot", {}).get("owner_id") != PLAYER):
                raise _denied()
            command = Command.from_mapping(payload["command"])
            if (command.campaign_id != CAMPAIGN or command.actor_id != ACTOR
                    or command.visibility is not Visibility.PUBLIC or command.action != "pf2e.check"):
                raise _denied()
            return command

        def resolve(command: Command) -> dict[str, Any]:
            return _result(service.submit_command(headers, json.dumps({
                "api_version": API_VERSION, "command": command.to_mapping(),
            })))

        def legacy_submit(args: dict[str, Any]) -> dict[str, Any]:
            # Existing pre-secret declarations and exact retries remain
            # valid; no guessed raw revision can address a later grant.
            if args.keys() != {"command"} or not isinstance(args["command"], dict):
                raise ProtocolError(INVALID_PARAMS, "Invalid exploration submission")
            if args["command"].get("campaign_id") != CAMPAIGN or args["command"].get("visibility") != "public":
                raise McpError("access_denied", "Public commands must use the session campaign")
            command = Command.from_mapping(args["command"])
            player_access()
            with repository.transaction() as tx:
                payload = tx.action_grant(CAMPAIGN, command.action_id)
                stored = granted(payload)
                # Decide legacy eligibility solely from the stored grant.
                # Comparing the caller's guess first would make the history
                # read conditional on knowing a potentially secret revision.
                if any(e.visibility != Visibility.PUBLIC and e.sequence <= stored.expected_revision
                       for e in tx.events(CAMPAIGN)):
                    raise _denied()
                if stored != command:
                    raise _denied()
            return resolve(command)

        def get_grant() -> dict[str, Any]:
            player_access()
            with repository.transaction() as tx:
                payload = tx.current_runtime_grant(CAMPAIGN)
                player_access()
                if payload is None:
                    return {"grant": None}
                command = granted(payload)
                return {"grant": {"handle": _grant_handle(key, command), "target": command.target_id}}

        def resolve_grant(handle: Any) -> dict[str, Any]:
            player_access()
            if not isinstance(handle, str) or len(handle) > 193 or "/" not in handle:
                raise _denied()
            action_id, mac = handle.rsplit("/", 1)
            if not IDENTIFIER.fullmatch(action_id) or not re.fullmatch("[0-9a-f]{64}", mac):
                raise _denied()
            with repository.transaction() as tx:
                command = granted(tx.action_grant(CAMPAIGN, action_id))
                if not hmac.compare_digest(handle, _grant_handle(key, command)):
                    raise _denied()
            # Immutable grant lookup plus the existing atomic executor
            # preserves exact retry even after the current grant disappears.
            return resolve(command)

        def dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "get_encounter" and not args:
                return encounter.project(token, lambda replay: {
                    **project_encounter(replay), "window": replay.window,
                })
            if name in _ENCOUNTER_ACTIONS:
                action = _ENCOUNTER_ACTIONS[name]
                required = {"request_id", "window"} | ({"path"} if action in ("stride", "step") else set())
                if args.keys() != required or (not operator and action in _CONTROL):
                    raise ProtocolError(INVALID_PARAMS, "Unexpected tool or arguments")
                return dict(encounter.execute(token, request_id=args["request_id"],
                                              window=args["window"], action=action, path=args.get("path")))
            if not operator:
                if name == "get_exploration_grant" and not args:
                    return get_grant()
                if name == "resolve_exploration_grant" and args.keys() == {"handle"}:
                    return resolve_grant(args["handle"])
                if name == "submit_command":
                    return legacy_submit(args)
            if name == _DISCOVER["name"] and not args:
                return _result(service.get_current_runtime_check(
                    headers, campaign_id=CAMPAIGN, actor_id=None if operator else ACTOR))
            if operator and name == _ISSUE["name"] and args.keys() == {"decision", "revision", "target", "dc"}:
                decision = args["decision"]
                if (not isinstance(decision, str) or len(decision) > 100 or not IDENTIFIER.fullmatch(decision)
                        or type(args["revision"]) is not int or args["revision"] < 0
                        or not isinstance(args["target"], str) or args["target"] not in _POLICY.targets
                        or type(args["dc"]) is not int or not _POLICY.min_dc <= args["dc"] <= _POLICY.max_dc):
                    raise ProtocolError(INVALID_PARAMS, "Invalid exploration declaration")
                cmd = _command(decision, "pf2e.check", args["revision"], campaign=CAMPAIGN,
                               actor=ACTOR, target=args["target"], visibility=Visibility.PUBLIC)
                # Compare-and-save at this exact revision: if combat starts
                # after the replay, save_action_grant rejects the stale grant;
                # if the grant wins, the encounter service sees it under lock.
                phase, revision = encounter.project(token, lambda replay: (
                    "exploration" if replay.combat.encounter is None else
                    "ended" if replay.combat.encounter.ended else "active", replay.revision,
                ))
                with repository.transaction() as tx:
                    existing = tx.action_grant(CAMPAIGN, cmd.action_id)
                # Exact previous issuance is idempotent, not a new grant.
                # The storage service compares the complete payload.
                if existing is None and (phase == "active" or revision != cmd.expected_revision):
                    raise _conflict()
                if existing is not None and (phase == "active" or revision != cmd.expected_revision):
                    if (existing.get("command") != cmd.to_mapping()
                            or existing.get("slot", {}).get("dc") != args["dc"]
                            or existing.get("runtime_issuer") != GM):
                        raise _conflict()
                return _result(service.issue_runtime_check(headers, json.dumps({
                    "api_version": API_VERSION, "command": cmd.to_mapping(),
                    "dc": args["dc"], "modifier": 4, "cost": 1})))
            if not operator:
                return adapter.call_tool(session, name, args)
            raise ProtocolError(INVALID_PARAMS, "Unexpected tool or arguments")

        def extra(name: str, args: dict[str, Any]) -> dict[str, Any]:
            try:
                return dispatch(name, args)
            except AccessDenied:
                raise _denied() from None
            except ContractError as exc:
                if exc.code is ErrorCode.FORBIDDEN:
                    raise _denied() from None
                if exc.code is ErrorCode.INVALID_COMMAND:
                    raise McpError("invalid_command", "Invalid command") from None
                raise _conflict() from None

        tools = ((_DISCOVER, _ISSUE) if operator else
                 (*adapter.list_available_tools(), _DISCOVER, _HANDLE_VIEW, _HANDLE_RESOLVE))
        return adapter.protocol(session, call_extra=extra,
                                extra_tools=tools + _encounter_tools(operator),
                                include_standard_tools=False)

    return _Gateway(repository, bind, token=player_token, host=host, require_https=require_https,
                    operator_token=operator_token, campaign_id=CAMPAIGN)


def create_local_app() -> WSGIApplication:
    """Gunicorn factory for a private, loopback-only SQLite runtime session."""
    import os
    from pathlib import Path

    from ttrpg_engine.integrations.mcp.__main__ import _projection_key
    from ttrpg_engine.storage.sqlite import StorageError

    directory = Path(os.environ["TTRPG_RUNTIME_DIR"])
    if not directory.is_absolute() or directory.is_symlink():
        raise ValueError("expected an absolute private runtime directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError("runtime directory must belong to the worker and be private")
    path = directory / "runtime-gm.sqlite"
    if path.is_symlink() or (directory / "public-ids.key").is_symlink():
        raise ValueError("symlink in runtime fixture")
    repository = SQLiteRepository(path)
    with repository.transaction() as tx:
        try:
            tx.campaign_revision(CAMPAIGN)
        except StorageError:
            tx.create_campaign(CAMPAIGN)
    return build_runtime_gateway(
        repository, _projection_key(directory), player_token=os.environ["TTRPG_RUNTIME_PLAYER_TOKEN"],
        operator_token=os.environ["TTRPG_RUNTIME_OPERATOR_TOKEN"], allowed_host="127.0.0.1:8765",
        require_https=False)
