"""Bounded synthetic PF2e encounter. Only the trusted server composes Commands."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, TypeVar, cast

from ttrpg_engine.combat.actions import Battlefield, CombatState, DamageComponent, Defense, Fighter, Weapon
from ttrpg_engine.combat.actions import service as combat
from ttrpg_engine.combat.encounter import Operation, Participant, start_encounter
from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER, Command, ContractError, ErrorCode, Role
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.maps import Cell, GridMap
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.security import AccessDenied, CampaignAuthorization
from ttrpg_engine.security import Operation as Permission
from ttrpg_engine.storage import postgres, sqlite

# Immutable versioned fixture. The start event persists this profile key and
# the complete initiative roster. Never change its meaning for existing logs.
ENCOUNTER_ID = "runtime-duel-v1"
PLAYER = "runtime-player"
GM = "runtime-gm"
ACTOR = "runtime-scout"
OPPONENT = "runtime-guard"
_ROSTER = (Participant(ACTOR, 6), Participant(OPPONENT, 4, enemy=True))
_FIELD = Battlefield(
    GridMap(8, 5, positions={ACTOR: Cell(1, 2), OPPONENT: Cell(4, 2)}),
    {
        ACTOR: Fighter(24, Defense(17), weapons={
            "sword": Weapon(8, (DamageComponent("slashing", "1d6+2"),),
                            critical_effect=combat.SWORD_CRITICAL_EFFECT),
        }),
        OPPONENT: Fighter(24, Defense(16), weapons={
            "club": Weapon(7, (DamageComponent("bludgeoning", "1d6+1"),)),
        }),
    },
)
_TARGETS = MappingProxyType({ACTOR: OPPONENT, OPPONENT: ACTOR})
_ACTIONS = MappingProxyType({
    "start": Operation.START.value, "advance": combat.TURN_SEQUENCE, "conclude": Operation.END.value,
    "stride": "combat.stride", "step": "combat.step", "strike": combat.STRIKE,
})
_CONTROL = frozenset({"start", "advance", "conclude"})
_WINDOW_SECONDS = 60
_T = TypeVar("_T")
_Transaction = sqlite.Transaction | postgres.Transaction


@dataclass(frozen=True, slots=True)
class EncounterReplay:
    """Private input for trusted projections. Never serialize this as a response."""

    access: ActorAccess
    actor_id: str
    revision: int
    combat: CombatState
    window: str | None


@dataclass(frozen=True)
class _LockedRepository:
    """Join COM-01/02 handlers to the caller's transaction, without a second commit."""

    tx: _Transaction

    def transaction(self) -> nullcontext[_Transaction]:
        return nullcontext(self.tx)


def _encode(*parts: object) -> bytes:
    return json.dumps(parts, separators=(",", ":"), allow_nan=False).encode()


def _identity(*parts: object) -> str:
    return hashlib.sha256(_encode(ENCOUNTER_ID, *parts)).hexdigest()


def _require(ok: bool) -> None:
    if not ok:
        raise ContractError(ErrorCode.ACTION_CONFLICT, "encounter action unavailable")


def _choices(action: str, path: list[list[int]] | None) -> list[list[int]] | None:
    _require(type(action) is str and action in _ACTIONS)
    if action not in ("stride", "step"):
        _require(path is None)
        return None
    if (type(path) is not list or not 2 <= len(path) <= 100
            or any(type(cell) is not list or len(cell) != 2
                   or any(type(axis) is not int or abs(axis) > MAX_INTEGER for axis in cell)
                   for cell in path)):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid movement")
    return [cell.copy() for cell in path]


class RuntimeEncounterService:
    """One server-configured campaign, one versioned duel, no caller-selected actors."""

    def __init__(
        self, repository: sqlite.SQLiteRepository | postgres.PostgresRepository,
        auth: CampaignAuthorization, *, campaign_id: str, window_key: bytes,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if (type(window_key) is not bytes or len(window_key) < 32
                or type(campaign_id) is not str or not IDENTIFIER.fullmatch(campaign_id)):
            raise ValueError("invalid runtime configuration")
        self._repository = repository
        self._auth = auth
        self._campaign = campaign_id
        self._key = window_key
        self._clock = clock

    def _access(self, token: str) -> ActorAccess:
        principal = self._auth.principal(token)
        if principal == PLAYER:
            permission, actor, role = Permission.ACTOR_WRITE, ACTOR, Role.PLAYER
        elif principal == GM:
            permission, actor, role = Permission.GM_WRITE, OPPONENT, Role.TRUSTED_GM
        else:
            raise AccessDenied()
        verified = self._auth.authorize(token, self._campaign, permission, actor_id=actor)
        if verified.principal_id != principal:
            raise AccessDenied()
        return ActorAccess(self._campaign, principal, role)

    def _window(self, state: CombatState, access: ActorAccess, revision: int, bucket: int) -> str | None:
        encounter = state.encounter
        actor = ACTOR if access.role is Role.PLAYER else OPPONENT
        if encounter is not None and encounter.ended:
            return None
        if access.role is Role.PLAYER and (
            encounter is None or encounter.current_actor != actor
            or not encounter.combatant(actor).actions or not all(f.hp for f in state.fighters.values())
        ):
            return None
        binding = _encode(
            "runtime-window-v1", self._campaign, ENCOUNTER_ID, access.principal_id, access.role,
            actor, encounter.current_actor if encounter else None,
            encounter.round_number if encounter else 0, revision, bucket,
        )
        return hmac.digest(self._key, binding, "sha256").hex()

    def _load(self, tx: _Transaction) -> tuple[int, CombatState]:
        history = tx.events(self._campaign)
        revision = tx.campaign_revision(self._campaign)
        _require(revision == len(history))
        other_active: set[str] = set()
        for event in history:
            if event.event_type not in (Operation.START, Operation.END):
                continue
            encounter_id = event.payload.get("encounter_id")
            if not isinstance(encounter_id, str):
                raise ContractError(ErrorCode.ACTION_CONFLICT, "encounter unavailable")
            if encounter_id != ENCOUNTER_ID:
                if event.event_type == Operation.START:
                    other_active.add(encounter_id)
                else:
                    other_active.discard(encounter_id)
                continue
            if event.event_type != Operation.START:
                continue
            _require(event.actor_id == GM and event.receipt_id is not None
                     and event.payload.get("participants") == tuple(asdict(p) for p in _ROSTER))
            assert event.receipt_id is not None
            receipt = tx.receipt(self._campaign, event.receipt_id)
            _require(receipt is not None and {
                actor: roll["total"] for actor, roll in receipt["initiative"].items()
            } == event.payload["initiative"])
        _require(not other_active)
        state = combat._replay(cast(sqlite.Transaction, tx), self._campaign, ENCOUNTER_ID, _FIELD, history)
        return revision, state

    def project(self, token: str, projector: Callable[[EncounterReplay], _T]) -> _T:
        """Server integration only. GM-05 supplies the trusted role-aware projector."""
        self._access(token)
        with self._repository.transaction() as tx:
            outstanding = tx.current_runtime_grant(self._campaign)
            access = self._access(token)
            revision, state = self._load(tx)
            window = None if outstanding else self._window(
                state, access, revision, int(self._clock()) // _WINDOW_SECONDS,
            )
        actor = ACTOR if access.role is Role.PLAYER else OPPONENT
        return projector(EncounterReplay(access, actor, revision, state, window))

    def window(self, token: str) -> str | None:
        return self.project(token, lambda replay: replay.window)

    def execute(
        self, token: str, *, request_id: str, window: str, action: str,
        path: list[list[int]] | None = None,
    ) -> dict[str, str]:
        """Expose only an acknowledgement, including on authenticated exact retry."""
        self._access(token)
        try:
            self._execute(token, request_id, window, action, _choices(action, path))
        except ContractError:
            # No private state, validation details or command-cache oracle.
            raise ContractError(ErrorCode.ACTION_CONFLICT, "encounter action unavailable") from None
        return {"status": "committed", "action": action}

    def _execute(
        self, token: str, request_id: str, window: str, action: str, path: list[list[int]] | None,
    ) -> None:
        _require(type(request_id) is str and IDENTIFIER.fullmatch(request_id) is not None
                 and type(window) is str and re.fullmatch("[0-9a-f]{64}", window) is not None)
        with self._repository.transaction() as tx:
            # BEGIN IMMEDIATE / SELECT FOR UPDATE. Recheck live credentials
            # after waiting for the campaign, even for completed requests.
            outstanding = tx.current_runtime_grant(self._campaign)
            access = self._access(token)
            gm = access.role is Role.TRUSTED_GM
            _require(gm or action not in _CONTROL)
            actor = GM if action in _CONTROL else OPPONENT if gm else ACTOR
            intent = _identity("intent", self._campaign, access.principal_id, actor, action, path, window)
            completed = tx.completed_command(self._campaign, request_id)
            if completed is not None:
                previous = Command.from_mapping(completed["command"])
                _require(previous.intent_id == intent and previous.actor_id == actor
                         and previous.action == _ACTIONS[action])
                return

            _require(outstanding is None)
            revision, state = self._load(tx)
            bucket = int(self._clock()) // _WINDOW_SECONDS
            _require(any(hmac.compare_digest(window, self._window(state, access, revision, b) or "")
                         for b in (bucket, bucket - 1)))
            encounter = state.encounter
            _require((action == "start") == (encounter is None))
            if action not in ("start", "conclude"):
                _require(all(f.hp > 0 for f in state.fighters.values()))
            if action not in _CONTROL:
                _require(encounter is not None and encounter.current_actor == actor
                         and encounter.combatant(actor).actions > 0)
            params: dict[str, Any] = {"encounter_id": ENCOUNTER_ID}
            target = None
            if action == "strike":
                target = _TARGETS[actor]
                weapon_id, = _FIELD.fighters[actor].weapons
                # Reject out-of-reach declarations before even reserving an intent.
                combat._require_melee_target(
                    state.grid, state.grid.positions[actor], state.grid.positions[target],
                    state.fighter(actor).weapons[weapon_id].reach,
                )
                params.update(weapon_id=weapon_id, ready_trigger_id=None)
            if path is not None:
                params.update(path=path, ready_trigger_id=None)
            command = Command.from_mapping({
                "schema_version": 1, "campaign_id": self._campaign, "request_id": request_id,
                "intent_id": intent, "action_id": _identity("slot", self._campaign, revision),
                "expected_revision": revision, "actor_id": actor, "target_id": target,
                "action": _ACTIONS[action], "rules_version": PF2E_REMASTER_RULES_VERSION,
                "visibility": "secret", "parameters": params,
            })
            _commit(tx, command, access, state)


def _commit(tx: _Transaction, command: Command, access: ActorAccess, state: CombatState) -> None:
    # The legacy handler annotations name SQLite, but both adapters expose
    # the same transaction operations. Keep the compatibility cast local.
    repo = cast(sqlite.SQLiteRepository, _LockedRepository(tx))
    if command.action == Operation.START:
        start_encounter(repo, command, access, _ROSTER)
    elif command.action == combat.STRIKE:
        combat._resolve_attack(repo, command, _FIELD)
    elif command.action == combat.TURN_SEQUENCE:
        encounter = state.encounter
        assert encounter is not None
        pending: tuple[EventEnvelope, ...] = ()
        if encounter.current_actor is not None:
            end = Command.from_mapping(command.to_mapping() | {
                "action": Operation.END_TURN.value, "actor_id": encounter.current_actor,
            })
            pending = (combat.prepare_economy(repo, end, access, _FIELD),)
        order = [c.participant.actor_id for c in encounter.combatants]
        index = order.index(encounter.cursor_actor) + 1 if encounter.cursor_actor else 0
        begin = Command.from_mapping(command.to_mapping() | {
            "action": Operation.BEGIN_TURN.value, "actor_id": order[index % len(order)],
        })
        first = combat.prepare_economy(repo, begin, access, _FIELD, pending=pending)
        combat.commit_turn_sequence(repo, command, access, _FIELD, (*pending, first))
    else:
        if command.action in combat.MOVE:
            event = combat._stage_movement(repo, command, _FIELD).event
        else:
            _require(command.action == Operation.END)
            event = combat.prepare_economy(repo, command, access, _FIELD)
        _require(tx.reserve(command) is None)
        tx.commit_event_result(command, event, {
            "status": "committed", "event_id": event.event_id, "revision": event.sequence,
        })
