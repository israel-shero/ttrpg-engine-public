"""Server-owned movement staging and atomic SQLite Strike resolution."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from ttrpg_engine.combat.encounter import (
    ActionKind,
    ActionRule,
    ActionResolver,
    EncounterState,
    Operation,
    prepare_transition,
)
from ttrpg_engine.combat.encounter.model import RULES_SOURCE as ENCOUNTER_SOURCE
from ttrpg_engine.combat.encounter.model import apply_event as apply_encounter_event
from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER, Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.maps import Cell, Cover, GridMap, PositionEvent
from ttrpg_engine.randomness import roll_dice
from ttrpg_engine.rulesets.pf2e.checks import (
    PF2E_REMASTER_RULES_VERSION,
    resolve_pf2e_check,
)
from ttrpg_engine.rulesets.pf2e.checks.resolver import retarget_pf2e_check
from ttrpg_engine.storage.sqlite import SQLiteRepository, Transaction

from .model import (
    PHYSICAL,
    RULES_SOURCE,
    DamageTrigger,
    Fighter,
    mitigate_damage,
    movement_cost,
    multiple_attack_penalty,
    require,
)

STRIKE = "combat.strike"
TURN_SEQUENCE = "combat.turn_sequence"
REACTIVE_SHIELD_STRIKE = "combat.reactive_shield_strike"
RECEIPT_ATTACKS = {STRIKE: RULES_SOURCE, REACTIVE_SHIELD_STRIKE: RULES_SOURCE}
COMBAT_ACTIONS = RECEIPT_ATTACKS | {TURN_SEQUENCE: ENCOUNTER_SOURCE}
RAISE_SHIELD = "combat.raise_shield"
SWORD_CRITICAL_EFFECT = "sword-off-guard"
MOVE = frozenset({"combat.stride", "combat.step"})
ATTACK_ACTIONS = frozenset({"combat.strike", "strike", "grapple", "shove", "trip",
                            "disarm", "escape", "reposition"})
COVER_AC = {Cover.NONE: 0, Cover.LESSER: 1, Cover.STANDARD: 2, Cover.GREATER: 4}
HIT = frozenset({"success", "critical_success"})


@dataclass(frozen=True, slots=True)
class Battlefield:
    """Trusted encounter-opening map and fighter profiles, retained for replay."""

    grid: GridMap
    fighters: Mapping[str, Fighter]

    def __post_init__(self) -> None:
        object.__setattr__(self, "fighters", MappingProxyType(dict(self.fighters)))


@dataclass(frozen=True, slots=True)
class CombatState:
    grid: GridMap
    fighters: Mapping[str, Fighter]
    encounter: EncounterState | None = None
    attacks: Mapping[str, int] = field(default_factory=dict)
    diagonals: Mapping[str, int] = field(default_factory=dict)
    sword_off_guard: frozenset[tuple[str, str]] = frozenset()
    previous_action: tuple[str, str] | None = None

    def __post_init__(self) -> None:
        for name in ("fighters", "attacks", "diagonals"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))

    def fighter(self, actor_id: str) -> Fighter:
        fighter = self.fighters.get(actor_id)
        if fighter is None or self.encounter is None:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "combatant unavailable")
        self.encounter.combatant(actor_id)
        return fighter


@dataclass(frozen=True, slots=True)
class Movement:
    event: EventEnvelope
    state: CombatState
    provokes_movement_reactions: bool


def _id(value: object) -> bool:
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def _require_gm(command: Command, access: ActorAccess) -> None:
    if (access.role is not Role.TRUSTED_GM or not access.principal_id
            or access.campaign_id != command.campaign_id):
        raise ContractError(ErrorCode.FORBIDDEN, "combat unavailable")


def _validate_declaration(command: Command, keys: set[str] | None) -> None:
    params = command.parameters
    if (command.visibility != Visibility.SECRET
            or command.rules_version != PF2E_REMASTER_RULES_VERSION
            or command.expected_revision >= MAX_INTEGER
            or (keys is not None and params.keys() != keys)
            or not _id(params.get("encounter_id"))):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid combat declaration")


def _action_event(
    command: Command, history: tuple[EventEnvelope, ...],
    encounter: EncounterState | None,
    *, cost: int = 1,
) -> EventEnvelope:
    # The economy rules are shared with COM-01. Hand already-replayed state to
    # its reducer, since combat Strike events carry their own SQLite receipts.
    require(encounter is not None and not encounter.ended, "encounter unavailable")
    params = command.parameters
    trigger_id = params.get("ready_trigger_id")
    action = command.action
    rule = ActionRule(action, ActionKind.ACTION, cost)
    envelope = EventEnvelope(
        schema_version=1, event_id=uuid4().hex, campaign_id=command.campaign_id,
        sequence=command.expected_revision + 1, causation_id=trigger_id,
        actor_id=command.actor_id, rules_version=command.rules_version,
        in_world_time=history[-1].in_world_time if history else 0,
        visibility=command.visibility, receipt_id=None,
        event_type=Operation.USE_READY if trigger_id is not None else Operation.ACT,
        rules_source=ENCOUNTER_SOURCE,
        payload={
            "encounter_id": params["encounter_id"], "action": action,
            "kind": rule.kind.value, "cost": rule.cost, "rule_trigger": None,
            "trigger_event_id": trigger_id,
        },
    )
    apply_encounter_event(encounter, envelope)
    return envelope


def _apply_movement(state: CombatState, event: EventEnvelope) -> CombatState:
    raw_path = event.payload["combat_path"]
    path = tuple(Cell(*cell) for cell in raw_path)
    actor_id = event.actor_id
    step = event.payload["action"] == "combat.step"
    cost = movement_cost(state.grid, actor_id, state.fighter(actor_id), path,
                         step=step, diagonals_used=state.diagonals.get(actor_id, 0))
    grid = state.grid.apply(PositionEvent(
        state.grid.revision + 1, actor_id, path[0], path[-1], state.grid.version,
    ))
    return replace(state, grid=grid, diagonals=dict(state.diagonals) | {
        actor_id: cost.diagonals_used,
    })


def _economy(state: CombatState, event: EventEnvelope) -> CombatState:
    encounter = apply_encounter_event(state.encounter, event)
    attack = (event.event_type == Operation.ACT
              and event.payload["action"] in ATTACK_ACTIONS
              and encounter.current_actor == event.actor_id)
    attacks, diagonals = dict(state.attacks), dict(state.diagonals)
    fighters = state.fighters
    off_guard = state.sword_off_guard
    previous_action = state.previous_action
    if event.event_type == Operation.BEGIN_TURN:
        fighter = fighters.get(event.actor_id)
        if fighter is not None and fighter.shield_raised:
            fighters = dict(fighters) | {event.actor_id: replace(fighter, shield_raised=False)}
        off_guard = frozenset(pair for pair in off_guard if pair[1] != event.actor_id)
        attacks.pop(event.actor_id, None)
        diagonals.pop(event.actor_id, None)
        previous_action = None
    if event.event_type == Operation.ACT:
        previous_action = (event.actor_id, event.payload["action"])
    if attack:
        attacks[event.actor_id] = attacks.get(event.actor_id, 0) + 1
    if (event.event_type in (Operation.ACT, Operation.USE_READY)
            and event.payload.get("action") == "combat.step"):
        encounter = replace(encounter, trigger_source=None)
    if (event.event_type in (Operation.ACT, Operation.USE_READY)
            and event.payload["action"] == RAISE_SHIELD):
        fighter = state.fighter(event.actor_id)
        shield = fighter.shield
        require(fighter.hp > 0 and shield is not None and not shield.broken and not shield.destroyed,
                "usable shield required")
        fighters = dict(fighters) | {event.actor_id: replace(fighter, shield_raised=True)}
    return replace(state, encounter=encounter, attacks=attacks, diagonals=diagonals,
                   fighters=fighters, sword_off_guard=off_guard, previous_action=previous_action)


def _require_reactive_shield(
    state: CombatState, attacker_id: str, defender_id: str,
) -> None:
    defender = state.fighter(defender_id)
    encounter = state.encounter
    assert encounter is not None
    combatant = encounter.combatant(defender_id)
    attacker = encounter.combatant(attacker_id)
    shield = defender.shield
    require(
        defender.reactive_shield and defender.hp > 0 and not defender.shield_raised
        and shield is not None and not shield.broken and not shield.destroyed
        and combatant.reaction and combatant.participant.enemy != attacker.participant.enemy,
        "Reactive Shield unavailable",
    )


def _strike_dc(
    state: CombatState, attacker_id: str, defender_id: str, *, reactive: bool = False,
) -> int:
    target = state.fighter(defender_id)
    cover = state.grid.cover(state.grid.positions[attacker_id], state.grid.positions[defender_id])
    return max(0, target.defense.ac + max(
        COVER_AC[cover], target.shield_ac_bonus if reactive or target.usable_raised_shield else 0,
    ) - 2 * _is_off_guard(state, defender_id, target))


def _is_off_guard(state: CombatState, target_id: str, target: Fighter) -> bool:
    return "off-guard" in target.conditions or any(
        affected == target_id for affected, _ in state.sword_off_guard
    )


def _replay_reactive_shield(
    state: CombatState, event: EventEnvelope, receipt: Mapping[str, Any], target_id: str,
) -> bool:
    reaction = receipt.get("reactive_shield")
    if event.event_type != REACTIVE_SHIELD_STRIKE:
        require(reaction is None, "unexpected Reactive Shield receipt")
        return False
    _require_reactive_shield(state, event.actor_id, target_id)
    require(isinstance(reaction, Mapping) and reaction.get("actor_id") == target_id
            and type(reaction.get("applied")) is bool and not receipt["shield_block"],
            "invalid Reactive Shield receipt")
    assert isinstance(reaction, Mapping)
    before, attack = reaction.get("trigger_attack"), receipt.get("attack")
    require(isinstance(before, Mapping) and isinstance(attack, Mapping),
            "invalid Reactive Shield check evidence")
    assert isinstance(before, Mapping) and isinstance(attack, Mapping)
    degree = before.get("final_degree")
    require(degree in ("success", "critical_success", "failure", "critical_failure"),
            "invalid Reactive Shield trigger result")
    applied = degree in ("success", "critical_success")
    require(
        reaction["applied"] is applied
        and (applied or before == attack)
        and before.get("dc") == _strike_dc(state, event.actor_id, target_id)
        and attack.get("dc") == _strike_dc(state, event.actor_id, target_id, reactive=applied)
        and all(before.get(key) == attack.get(key) for key in (
            "selected_die", "raw_draws", "total", "breakdown", "fortune_mode",
        )),
        "invalid Reactive Shield check evidence",
    )
    return applied


def _apply_strike(state: CombatState, event: EventEnvelope, receipt: Mapping[str, Any]) -> CombatState:
    target_id = event.payload["target_id"]
    target = state.fighter(target_id)
    reactive_shield = _replay_reactive_shield(state, event, receipt, target_id)
    raw_damage = receipt["damage"]
    components = tuple((line["damage_type"], line["amount"]) for line in raw_damage)
    damage = mitigate_damage(components, target.defense)
    loss = sum(damage.values())
    shield = target.shield
    inner = _strike_economy(event)
    state = _economy(state, inner)
    encounter = state.encounter
    if reactive_shield:
        assert encounter is not None
        combatant = encounter.combatant(target_id)
        encounter = encounter._with_combatant(replace(combatant, reaction=False))
        target = replace(target, shield_raised=True)
    if (receipt["shield_block"] and shield is not None and target.usable_raised_shield
            and any(damage.get(kind, 0) > 0 for kind in PHYSICAL)):
        require(encounter is not None and encounter.combatant(target_id).reaction,
                "shield reaction unavailable on replay")
        assert encounter is not None
        physical_damage = sum(damage.get(kind, 0) for kind in PHYSICAL)
        loss -= min(physical_damage, shield.hardness)
        shield = shield.damage(physical_damage)
        defender = encounter.combatant(target_id)
        encounter = encounter._with_combatant(replace(defender, reaction=False))
    target = replace(target, hp=max(0, target.hp - loss), shield=shield)
    off_guard = state.sword_off_guard
    if receipt["critical_effect"] == SWORD_CRITICAL_EFFECT:
        off_guard = off_guard | {(target_id, event.actor_id)}
    return replace(state, encounter=encounter, sword_off_guard=off_guard,
                   fighters=dict(state.fighters) | {target_id: target})


def _strike_economy(event: EventEnvelope) -> EventEnvelope:
    return replace(
        event, event_type=Operation(event.payload["economy_operation"]), receipt_id=None,
        actor_id=event.payload.get("economy_actor_id", event.actor_id),
        rules_source=ENCOUNTER_SOURCE, payload=event.payload["economy"],
        causation_id=event.payload["economy"].get("trigger_event_id"),
    )


def _apply_combat_action(state: CombatState, event: EventEnvelope, resolution: Mapping[str, Any]) -> CombatState:
    if event.event_type == TURN_SEQUENCE:
        return _economy(state, _strike_economy(event))
    return _apply_strike(state, event, resolution)




def _apply_deterministic(state: CombatState, event: EventEnvelope) -> CombatState:
    if event.payload.get("action") in MOVE and event.event_type in (
        Operation.ACT, Operation.USE_READY,
    ):
        state = _apply_movement(state, event)
    return _economy(state, event)


def _apply_pending(
    state: CombatState, pending: tuple[EventEnvelope, ...],
    campaign_id: str, encounter_id: str, revision: int,
) -> CombatState:
    require(len(pending) <= 20, "too many pending transitions")
    for index, event in enumerate(pending, start=1):
        require(event.campaign_id == campaign_id and event.sequence == revision + index
                and event.payload.get("encounter_id") == encounter_id
                and event.event_type.startswith("encounter.") and event.receipt_id is None
                and event.event_type != Operation.START,
                "invalid pending encounter transition")
        state = _apply_deterministic(state, event)
    return state


def _resolution_hash(resolution: Mapping[str, Any]) -> str:
    canonical = json.dumps(resolution, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(canonical.encode()).hexdigest()


def _pending_events(event: EventEnvelope) -> tuple[EventEnvelope, ...]:
    return tuple(EventEnvelope(**entry) for entry in event.payload["pending"])


def _replay(
    tx: Transaction, campaign_id: str, encounter_id: str, battlefield: Battlefield,
    history: tuple[EventEnvelope, ...],
) -> CombatState:
    state = CombatState(
        battlefield.grid, battlefield.fighters,
    )
    seen_receipts: set[str] = set()
    for event in history:
        if event.campaign_id != campaign_id or event.payload.get("encounter_id") != encounter_id:
            continue
        if event.event_type in COMBAT_ACTIONS:
            receipt_id = event.receipt_id
            if (event.rules_source != COMBAT_ACTIONS[event.event_type] or event.visibility != Visibility.SECRET
                    or event.rules_version != PF2E_REMASTER_RULES_VERSION):
                raise ContractError(ErrorCode.ACTION_CONFLICT, "invalid combat history")
            if receipt_id is None:
                if event.event_type in RECEIPT_ATTACKS or not isinstance(event.payload.get("resolution"), Mapping):
                    raise ContractError(ErrorCode.ACTION_CONFLICT, "missing combat receipt")
                resolution = dict(event.payload["resolution"])
            else:
                # Historical turn records retain their original receipt binding.
                receipt = tx.receipt(campaign_id, receipt_id)
                if (receipt_id in seen_receipts or receipt is None
                        or receipt.get("event_hash") != event.event_hash()):
                    raise ContractError(ErrorCode.ACTION_CONFLICT, "unbound Strike receipt")
                seen_receipts.add(receipt_id)
                resolution = {key: value for key, value in receipt.items() if key != "event_hash"}
            if _resolution_hash(resolution) != event.payload.get("resolution_hash"):
                raise ContractError(ErrorCode.ACTION_CONFLICT, "unbound Strike receipt")
            state = _apply_pending(
                state, _pending_events(event), campaign_id, encounter_id, event.sequence - 1,
            )
            state = _apply_combat_action(state, event, resolution)
        elif event.event_type.startswith("combat."):
            raise ContractError(ErrorCode.ACTION_CONFLICT, "unsupported combat history in this profile")
        elif event.event_type.startswith("encounter."):
            state = _apply_deterministic(state, event)
    return state


def load_combat(
    repository: SQLiteRepository, campaign_id: str, encounter_id: str, battlefield: Battlefield,
) -> CombatState:
    """Rebuild trusted combat state exclusively from committed campaign history."""
    with repository.transaction() as tx:
        return _replay(tx, campaign_id, encounter_id, battlefield, tx.events(campaign_id))


def prepare_economy(
    repository: SQLiteRepository, command: Command, access: ActorAccess, battlefield: Battlefield,
    *, pending: tuple[EventEnvelope, ...] = (), resolve_action: ActionResolver | None = None,
) -> EventEnvelope:
    """Stage a COM-01 turn or trigger event on top of combat-aware history."""
    _require_gm(command, access)
    _validate_declaration(command, None)
    params = command.parameters
    action = params.get("action")
    if isinstance(action, str) and (action in MOVE or action in COMBAT_ACTIONS) and command.action in (
        Operation.ACT, Operation.USE_READY,
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "use the matching combat entry point")
    with repository.transaction() as tx:
        if tx.campaign_revision(command.campaign_id) != command.expected_revision:
            raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
        history = tx.events(command.campaign_id)
        state = _replay(tx, command.campaign_id, params["encounter_id"], battlefield, history)
        state = _apply_pending(
            state, pending, command.campaign_id, params["encounter_id"], command.expected_revision,
        )
        economy_history: list[EventEnvelope] = []
        for event in history:
            if event.event_type in COMBAT_ACTIONS:
                economy_history.extend(_pending_events(event))
                economy_history.append(_strike_economy(event))
            else:
                economy_history.append(event)
        economy_history.extend(pending)
        normalized = tuple(replace(event, sequence=index)
                           for index, event in enumerate(economy_history, start=1))
        normalized_command = Command.from_mapping(command.to_mapping() | {
            "expected_revision": len(normalized),
        })
        def resolve(encounter: EncounterState, actor_id: str, action_id: str) -> ActionRule | None:
            if action_id in (MOVE | {RAISE_SHIELD, STRIKE}):
                return ActionRule(action_id, ActionKind.ACTION, 1)
            return resolve_action(encounter, actor_id, action_id) if resolve_action else None

        event = prepare_transition(
            normalized_command, access, normalized, resolve_action=resolve,
        ).event
        event = replace(event, sequence=command.expected_revision + len(pending) + 1)
        _apply_deterministic(state, event)
        return event


def prepare_movement(
    repository: SQLiteRepository, command: Command, access: ActorAccess, battlefield: Battlefield,
    *, pending: tuple[EventEnvelope, ...] = (),
) -> Movement:
    """Validate Stride or Step and stage a receipt-free campaign event for append."""
    _require_gm(command, access)
    return _stage_movement(repository, command, battlefield, pending=pending)


def _stage_movement(
    repository: SQLiteRepository, command: Command, battlefield: Battlefield,
    *, pending: tuple[EventEnvelope, ...] = (),
) -> Movement:
    """Internal mechanics after GM authorization or bounded runtime ownership checks."""
    _validate_declaration(command, {"encounter_id", "path", "ready_trigger_id"})
    params = command.parameters
    trigger_id = params["ready_trigger_id"]
    if (command.action not in MOVE or command.target_id is not None
            or (trigger_id is not None and not _id(trigger_id))
            or type(params["path"]) is not list or not 2 <= len(params["path"]) <= 100
            or any(type(cell) is not list or len(cell) != 2
                   or any(type(axis) is not int for axis in cell) for cell in params["path"])):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid movement declaration")
    with repository.transaction() as tx:
        if tx.campaign_revision(command.campaign_id) != command.expected_revision:
            raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
        history = tx.events(command.campaign_id)
        state = _replay(tx, command.campaign_id, params["encounter_id"], battlefield, history)
        state = _apply_pending(
            state, pending, command.campaign_id, params["encounter_id"], command.expected_revision,
        )
        require(state.fighter(command.actor_id).hp > 0, "actor unavailable")
        staged_command = Command.from_mapping(command.to_mapping() | {
            "expected_revision": command.expected_revision + len(pending),
        })
        event = _action_event(staged_command, history, state.encounter)
        event = replace(event, payload=dict(event.payload) | {"combat_path": params["path"]})
        staged = _economy(_apply_movement(state, event), event)
        return Movement(event, staged, command.action == "combat.stride")


def _require_melee_target(grid: GridMap, source: Cell, target: Cell, reach: int) -> None:
    if not grid.in_reach(source, target, reach) or not grid.line_of_sight(source, target):
        raise ContractError(ErrorCode.ACTION_CONFLICT, "target unavailable")


def strike(
    repository: SQLiteRepository, command: Command, access: ActorAccess, battlefield: Battlefield,
    *, shield_block_actor: str | None = None, reactive_shield_actor: str | None = None,
    pending: tuple[EventEnvelope, ...] = (),
) -> dict[str, Any]:
    """Commit an approved melee Strike and any pre-authorized defender reaction.

    Reactive Shield is only spent if the original check hits. This trusted
    entry point does not solicit a new decision or accept player reaction input.
    """
    _require_gm(command, access)
    return _resolve_attack(repository, command, battlefield, shield_block_actor=shield_block_actor,
                           reactive_shield_actor=reactive_shield_actor, pending=pending)


def _resolve_attack(
    repository: SQLiteRepository, command: Command, battlefield: Battlefield,
    *, shield_block_actor: str | None = None, reactive_shield_actor: str | None = None,
    pending: tuple[EventEnvelope, ...] = (),
) -> dict[str, Any]:
    """Internal mechanics after GM authorization or bounded runtime ownership checks."""
    keys = {"encounter_id", "weapon_id", "ready_trigger_id"}
    _validate_declaration(command, keys)
    params = command.parameters
    actor_id, target_id = command.actor_id, command.target_id
    trigger_id = params.get("ready_trigger_id")
    if (command.action != STRIKE or target_id is None or not _id(params["weapon_id"])
            or trigger_id is not None and not _id(trigger_id)):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid Strike declaration")
    require(len(pending) <= 20, "too many pending transitions")
    if any(actor is not None and actor != target_id
           for actor in (shield_block_actor, reactive_shield_actor)):
        raise ContractError(ErrorCode.FORBIDDEN, "shield response requires the defender")
    if shield_block_actor is not None and reactive_shield_actor is not None:
        raise ContractError(ErrorCode.INVALID_COMMAND, "choose one shield reaction")
    reservation_params = params | {
        "shield_block_actor": shield_block_actor,
        "pending_events": [event.event_hash() for event in pending],
    }
    # Preserve existing exact retry fingerprints for ordinary Strikes.
    if reactive_shield_actor is not None:
        reservation_params["reactive_shield_actor"] = reactive_shield_actor
    reservation = Command.from_mapping(command.to_mapping() | {"parameters": reservation_params})
    with repository.transaction() as tx:
        previous = tx.reserve(reservation)
        if previous is not None:
            return previous

        history = tx.events(command.campaign_id)
        state = _replay(tx, command.campaign_id, params["encounter_id"], battlefield, history)
        state = _apply_pending(
            state, pending, command.campaign_id, params["encounter_id"], command.expected_revision,
        )
        assert target_id is not None
        attacker, defender = state.fighter(actor_id), state.fighter(target_id)
        require(actor_id != target_id and attacker.hp > 0, "invalid Strike participants")
        weapon = attacker.weapons.get(params["weapon_id"])
        source, target = state.grid.positions.get(actor_id), state.grid.positions.get(target_id)
        if weapon is None or source is None or target is None:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "target unavailable")
        grid = state.grid
        _require_melee_target(grid, source, target, weapon.reach)
        economy = _action_event(command, history, state.encounter)
        if shield_block_actor is not None:
            require(defender.shield_block and defender.usable_raised_shield
                    and state.encounter is not None and state.encounter.combatant(target_id).reaction,
                    "shield response unavailable")

        if reactive_shield_actor is not None:
            _require_reactive_shield(state, actor_id, target_id)
        off_guard = _is_off_guard(state, target_id, defender)
        dc = _strike_dc(state, actor_id, target_id)
        # Ready ends the turn and retains the attack count until the next turn starts.
        penalty = multiple_attack_penalty(state.attacks.get(actor_id, 0), weapon.agile)
        check = resolve_pf2e_check(dc=dc, base_modifier=weapon.attack_modifier + penalty)
        reaction = None
        if reactive_shield_actor is not None:
            applied = check.final_degree in HIT
            reaction = {"actor_id": target_id, "applied": applied, "trigger_attack": asdict(check)}
            if applied:
                check = retarget_pf2e_check(
                    check, dc=_strike_dc(state, actor_id, target_id, reactive=True),
                )
        critical = check.final_degree == "critical_success"
        damage: list[dict[str, Any]] = []
        if check.final_degree in HIT:
            for index, component in enumerate(weapon.damage):
                if component.trigger is DamageTrigger.CRITICAL and not critical:
                    continue
                if component.condition is not None and component.condition not in defender.conditions and not (
                    off_guard and component.condition == "off-guard"
                ):
                    continue
                roll = roll_dice(component.expression)
                multiplier = 2 if critical and component.trigger is DamageTrigger.HIT else 1
                damage.append({
                    "damage_type": component.damage_type, "roll": asdict(roll),
                    "amount": max(int(index == 0), roll.total) * multiplier,
                })
        resolution = {
            "attack": asdict(check), "damage": damage,
            "shield_block": shield_block_actor is not None,
            "critical_effect": weapon.critical_effect if critical else None,
        }
        payload = {"encounter_id": params["encounter_id"], "target_id": target_id,
                   "weapon_id": params["weapon_id"]}
        event_type = None
        if reaction is not None:
            resolution["reactive_shield"] = reaction
            # Older engines reject this event instead of silently losing the raised shield.
            event_type = REACTIVE_SHIELD_STRIKE
        return _commit_combat(tx, reservation, state, economy, history, pending, payload,
                              resolution, event_type=event_type)


def _commit_combat(
    tx: Transaction, reservation: Command, state: CombatState, economy: EventEnvelope,
    history: tuple[EventEnvelope, ...], pending: tuple[EventEnvelope, ...],
    payload: dict[str, Any], resolution: dict[str, Any], *, event_type: str | None = None,
) -> dict[str, Any]:
    deterministic = reservation.action == TURN_SEQUENCE
    event_type = event_type or reservation.action
    if deterministic:
        payload = payload | {"resolution": resolution}
    event = replace(
        economy, event_type=event_type, receipt_id=None if deterministic else uuid4().hex,
        sequence=reservation.expected_revision + 1, actor_id=reservation.actor_id,
        rules_source=COMBAT_ACTIONS[event_type],
        causation_id=economy.causation_id if any(e.event_id == economy.causation_id for e in history) else None,
        payload=payload | {
            "economy": economy.payload, "economy_operation": str(economy.event_type),
            "resolution_hash": _resolution_hash(resolution),
            "pending": [json.loads(transition.canonical_json()) for transition in pending],
        },
    )
    _apply_combat_action(state, event, resolution)
    result: dict[str, Any] = {"status": "committed", "event_id": event.event_id}
    if deterministic:
        result["revision"] = event.sequence
        tx.commit_event_result(reservation, event, result)
    else:
        result["receipt_id"] = event.receipt_id
        tx.commit_outcome(reservation, event, resolution | {"event_hash": event.event_hash()}, result)
    return result


def commit_turn_sequence(
    repository: SQLiteRepository, command: Command, access: ActorAccess, battlefield: Battlefield,
    transitions: tuple[EventEnvelope, ...],
) -> dict[str, Any]:
    """Persist trusted turn transitions as one replayable revision."""
    _require_gm(command, access)
    _validate_declaration(command, {"encounter_id"})
    if (command.action != TURN_SEQUENCE or command.target_id is not None
            or command.actor_id != access.principal_id
            or not 1 <= len(transitions) <= 20
            or any(event.event_type not in {Operation.BEGIN_TURN, Operation.END_TURN} for event in transitions)):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid turn sequence")
    params = command.parameters
    reservation = Command.from_mapping(command.to_mapping() | {
        "parameters": params | {"transitions": [event.event_hash() for event in transitions]},
    })
    with repository.transaction() as tx:
        previous = tx.reserve(reservation)
        if previous is not None:
            return previous
        history = tx.events(command.campaign_id)
        state = _replay(tx, command.campaign_id, params["encounter_id"], battlefield, history)
        state = _apply_pending(
            state, transitions[:-1], command.campaign_id, params["encounter_id"], command.expected_revision,
        )
        final = transitions[-1]
        require(final.campaign_id == command.campaign_id
                and final.sequence == command.expected_revision + len(transitions)
                and final.payload.get("encounter_id") == params["encounter_id"]
                and final.receipt_id is None and final.rules_source == ENCOUNTER_SOURCE,
                "invalid final turn transition")
        return _commit_combat(tx, reservation, state, transitions[-1], history, transitions[:-1], {
            "encounter_id": params["encounter_id"], "economy_actor_id": final.actor_id,
        }, {"transitions": len(transitions)})
