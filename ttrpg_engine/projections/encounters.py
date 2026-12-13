"""Role-filtered views of a trusted GM-04 replay snapshot."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ttrpg_engine.contracts import IDENTIFIER, Role
from ttrpg_engine.projections import ProjectionError

if TYPE_CHECKING:
    from ttrpg_engine.combat.actions import CombatState
    from ttrpg_engine.combat.encounter.model import Combatant, EncounterState
    from ttrpg_engine.combat.runtime_encounter import EncounterReplay


def project_encounter(
    replay: EncounterReplay, *, campaign_id: str | None = None, actor_id: str | None = None,
) -> dict[str, Any]:
    """Use as a server-installed callback to RuntimeEncounterService.project.

    Optional scope assertions must match the authenticated campaign and
    controlled actor. The trusted replay determines the role. The returned
    JSON-ready view omits action windows, receipts and events.
    """
    # Import after security and the projection package have initialized.
    from ttrpg_engine.combat.runtime_encounter import ACTOR, ENCOUNTER_ID, GM, OPPONENT, PLAYER

    access = replay.access
    if access.role is Role.PLAYER:
        expected = (PLAYER, ACTOR)
    elif access.role is Role.TRUSTED_GM:
        expected = (GM, OPPONENT)
    else:
        raise ProjectionError()
    if (
        (access.principal_id, replay.actor_id) != expected
        or not isinstance(access.campaign_id, str) or not IDENTIFIER.fullmatch(access.campaign_id)
        or (campaign_id is not None and campaign_id != access.campaign_id)
        or (actor_id is not None and actor_id != replay.actor_id)
    ):
        raise ProjectionError()

    combat = replay.combat
    encounter = combat.encounter
    if encounter is not None and (
        encounter.campaign_id != access.campaign_id or encounter.encounter_id != ENCOUNTER_ID
        or replay.actor_id not in {entry.participant.actor_id for entry in encounter.combatants}
        or any(entry.participant.actor_id not in combat.fighters for entry in encounter.combatants)
    ):
        raise ProjectionError()
    phase = "exploration" if encounter is None else "ended" if encounter.ended else "active"
    if access.role is Role.PLAYER:
        return {
            "phase": phase,
            "encounter": None if encounter is None else _player_view(combat, encounter, replay.actor_id),
        }
    return {
        "phase": phase,
        "campaign_id": access.campaign_id,
        "revision": replay.revision,
        "encounter": None if encounter is None else _gm_view(combat, encounter),
    }


def _position(combat: CombatState, actor_id: str) -> list[int] | None:
    cell = combat.grid.positions.get(actor_id)
    return None if cell is None else [cell.x, cell.y]


def _player_view(combat: CombatState, encounter: EncounterState, actor_id: str) -> dict[str, Any]:
    visible = {
        entry.participant.actor_id for entry in encounter.combatants
        if not entry.participant.hidden or entry.participant.actor_id == actor_id
    }
    # The bounded encounter exposes only off-guard. Exclude effects whose
    # source is hidden and order the roster independently of initiative.
    visible_off_guard = {target for target, source in combat.sword_off_guard if source in visible}
    return {
        "owned_actor": {
            "actor_id": actor_id,
            "hp": combat.fighters[actor_id].hp,
            "actions": encounter.combatant(actor_id).actions,
        },
        "your_turn": not encounter.ended and encounter.current_actor == actor_id,
        "participants": [
            {
                "actor_id": visible_id,
                "position": _position(combat, visible_id),
                "conditions": ["off-guard"] if (
                    visible_id in visible_off_guard or "off-guard" in combat.fighters[visible_id].conditions
                ) else [],
            }
            for visible_id in sorted(visible)
        ],
    }


def _gm_participant(combat: CombatState, entry: Combatant) -> dict[str, Any]:
    participant = entry.participant
    actor_id = participant.actor_id
    fighter = combat.fighters[actor_id]
    return {
        "actor_id": actor_id,
        "position": _position(combat, actor_id),
        "hidden": participant.hidden,
        "enemy": participant.enemy,
        "hp": fighter.hp,
        "ac": fighter.defense.ac,
        "speed": fighter.speed,
        "immunities": sorted(fighter.defense.immunities),
        "weaknesses": dict(fighter.defense.weaknesses),
        "resistances": dict(fighter.defense.resistances),
        "conditions": sorted(fighter.conditions),
        "initiative": entry.initiative,
        "initiative_skill": participant.skill,
        "initiative_modifier": participant.modifier,
        "actions": entry.actions,
        "reaction": entry.reaction,
        "attacks": combat.attacks.get(actor_id, 0),
        "diagonals": combat.diagonals.get(actor_id, 0),
        "weapons": {
            weapon_id: {
                "attack_modifier": weapon.attack_modifier,
                "reach": weapon.reach,
                "agile": weapon.agile,
                "critical_effect": weapon.critical_effect,
                "damage": [
                    {"type": part.damage_type, "expression": part.expression,
                     "trigger": part.trigger.value, "condition": part.condition}
                    for part in weapon.damage
                ],
            }
            for weapon_id, weapon in sorted(fighter.weapons.items())
        },
    }


def _gm_view(combat: CombatState, encounter: EncounterState) -> dict[str, Any]:
    return {
        "encounter_id": encounter.encounter_id,
        "round": encounter.round_number,
        "current_actor": encounter.current_actor,
        "grid": {
            "width": combat.grid.width,
            "height": combat.grid.height,
            "terrain": [
                {"position": [cell.x, cell.y], "type": terrain.value}
                for cell, terrain in sorted(combat.grid.terrain.items())
            ],
        },
        "participants": [_gm_participant(combat, entry) for entry in encounter.combatants],
        "sword_off_guard": [
            {"target": target, "source": source} for target, source in sorted(combat.sword_off_guard)
        ],
    }
