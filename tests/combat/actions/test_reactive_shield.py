from dataclasses import replace
from unittest.mock import patch

import pytest

from tests.combat.actions import test_combat_actions as fixtures
from ttrpg_engine.characters import RulesConfig
from ttrpg_engine.combat.actions import Battlefield, load_combat, prepare_economy, strike
from ttrpg_engine.combat.actions import service
from ttrpg_engine.combat.encounter import Operation
from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import ContractError, ErrorCode, Role
from ttrpg_engine.inventory import Durability
from ttrpg_engine.maps import Cell, GridMap, Terrain
from ttrpg_engine.rulesets.pf2e.progression import (
    FREE_ARCHETYPE_SLOT, BuildFacts, LevelPlan, Progression, Selection,
)
from ttrpg_engine.rulesets.pf2e.progression.bastion import (
    BASTION_DEDICATION, BASTION_FEATURES, SHIELD_BLOCK_ENTITLEMENT, apply_bastion,
)
from ttrpg_engine.storage.sqlite import SQLiteRepository


@pytest.fixture
def encounter():
    case = fixtures.TestCombatActions()
    case.setUp()
    previous = case.battlefield
    progression = Progression(BASTION_FEATURES, {
        1: LevelPlan(BuildFacts()),
        2: LevelPlan(BuildFacts(tags=frozenset({SHIELD_BLOCK_ENTITLEMENT}))),
    }, RulesConfig(free_archetype=True))
    selected = progression.advance(progression.start((), xp=1000), (
        Selection(FREE_ARCHETYPE_SLOT, BASTION_DEDICATION.ref),
    ))
    guard = apply_bastion(
        progression, selected, replace(previous.fighters["guard"], shield_raised=False),
    )
    case.battlefield = Battlefield(
        GridMap(8, 5, {}, previous.grid.positions),
        dict(previous.fighters) | {"guard": guard},
    )
    try:
        yield case
    finally:
        case.doCleanups()


def test_reaction_can_flip_hit_to_miss_and_replay_without_an_extra_roll(encounter):
    c = encounter
    command = c.strike_command()
    with patch(fixtures.RANDOM, side_effect=[4]) as rng:
        result = strike(c.repo, command, fixtures.GM, c.battlefield,
                        pending=(c.begin,), reactive_shield_actor="guard")
        assert strike(c.repo, command, fixtures.GM, c.battlefield,
                      pending=(c.begin,), reactive_shield_actor="guard") == result
        with pytest.raises(ContractError, match="request payload changed"):
            strike(c.repo, command, fixtures.GM, c.battlefield, pending=(c.begin,))
        assert rng.call_count == 1
    receipt = c.stored_receipt(result)
    before = receipt["reactive_shield"]["trigger_attack"]
    after = receipt["attack"]
    assert (before["final_degree"], before["dc"]) == ("success", 13)
    assert (after["final_degree"], after["dc"]) == ("failure", 15)
    assert before["raw_draws"] == after["raw_draws"] == [5]
    assert receipt["reactive_shield"]["applied"] is True
    assert receipt["damage"] == [] and not receipt["shield_block"]
    with patch(fixtures.RANDOM) as rng:
        replayed = load_combat(SQLiteRepository(c.path), fixtures.CAMPAIGN,
                               fixtures.ENCOUNTER, c.battlefield)
        rng.assert_not_called()
    assert replayed.fighter("guard").hp == 80
    assert replayed.fighter("guard").shield == c.battlefield.fighters["guard"].shield
    assert replayed.fighter("guard").shield_raised
    assert replayed.encounter.combatant("guard").reaction is False
    assert replayed.encounter.combatant("scout").actions == 2
    assert replayed.attacks["scout"] == 1


def test_miss_does_not_raise_the_shield_or_spend_the_reaction(encounter):
    c = encounter
    with patch(fixtures.RANDOM, side_effect=[1]) as draw:
        result = strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
                        pending=(c.begin,), reactive_shield_actor="guard")
        draw.assert_called_once()
    receipt = c.stored_receipt(result)
    assert receipt["attack"] == receipt["reactive_shield"]["trigger_attack"]
    assert receipt["reactive_shield"]["applied"] is False
    state = load_combat(c.repo, fixtures.CAMPAIGN, fixtures.ENCOUNTER, c.battlefield)
    assert not state.fighter("guard").shield_raised
    assert state.encounter.combatant("guard").reaction


def test_natural_twenty_is_regraded_and_only_final_hit_damage_is_rolled(encounter):
    c = encounter
    guard = c.battlefield.fighters["guard"]
    c.battlefield = replace(c.battlefield, fighters=dict(c.battlefield.fighters) | {
        "guard": replace(guard, defense=replace(guard.defense, ac=27)),
    })
    with patch(fixtures.RANDOM, side_effect=[19, 3, 1]) as draw:
        result = strike(c.repo, c.strike_command("agile"), fixtures.GM, c.battlefield,
                        pending=(c.begin,), reactive_shield_actor="guard")
        assert [call.args for call in draw.call_args_list] == [(20,), (8,), (4,)]
    receipt = c.stored_receipt(result)
    before = receipt["reactive_shield"]["trigger_attack"]
    after = receipt["attack"]
    assert (before["base_degree"], before["final_degree"]) == ("success", "critical_success")
    assert (after["base_degree"], after["final_degree"]) == ("failure", "success")
    assert before["raw_draws"] == after["raw_draws"] == [20]
    assert receipt["critical_effect"] is None
    assert [(line["damage_type"], line["amount"]) for line in receipt["damage"]] == [
        ("slashing", 4), ("fire", 2),
    ]


def test_reactive_shield_does_not_stack_with_greater_cover(encounter):
    c = encounter
    c.battlefield = replace(c.battlefield, grid=GridMap(
        8, 5, {Cell(2, 0): Terrain.HIGH_BARRIER}, c.battlefield.grid.positions,
    ))
    with patch(fixtures.RANDOM, side_effect=[8, 3]):
        result = strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
                        pending=(c.begin,), reactive_shield_actor="guard")
    receipt = c.stored_receipt(result)
    assert receipt["reactive_shield"]["applied"]
    assert receipt["reactive_shield"]["trigger_attack"]["dc"] == receipt["attack"]["dc"] == 17
    assert receipt["attack"]["final_degree"] == "success"


def test_raise_affects_later_strikes_until_the_defenders_turn(encounter):
    c = encounter
    with patch(fixtures.RANDOM, side_effect=[4, 1]):
        strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
               pending=(c.begin,), reactive_shield_actor="guard")
        follow_up = strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield)
    assert c.stored_receipt(follow_up)["attack"]["dc"] == 15
    end = prepare_economy(c.repo, c.command(Operation.END_TURN), fixtures.GM, c.battlefield)
    begin = prepare_economy(c.repo, c.command(Operation.BEGIN_TURN, actor="guard"),
                            fixtures.GM, c.battlefield, pending=(end,))
    service.commit_turn_sequence(
        c.repo, c.command(service.TURN_SEQUENCE, actor=fixtures.GM.principal_id),
        fixtures.GM, c.battlefield, (end, begin),
    )
    state = load_combat(c.repo, fixtures.CAMPAIGN, fixtures.ENCOUNTER, c.battlefield)
    assert not state.fighter("guard").shield_raised
    assert state.encounter.combatant("guard").reaction


@pytest.mark.parametrize("override", [
    {"reactive_shield": False},
    {"shield": None},
    {"shield": Durability(3, 12, 6, 5)},
    {"shield_raised": True},
    {"hp": 0},
])
def test_invalid_reactive_shield_requests_are_rejected_before_rolling(encounter, override):
    c = encounter
    c.battlefield = replace(c.battlefield, fighters=dict(c.battlefield.fighters) | {
        "guard": replace(c.battlefield.fighters["guard"], **override),
    })
    with patch(fixtures.RANDOM) as rng, pytest.raises(ContractError, match="Reactive Shield unavailable"):
        strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
               pending=(c.begin,), reactive_shield_actor="guard")
    rng.assert_not_called()


def test_wrong_actor_stacking_and_player_access_never_roll(encounter):
    c = encounter
    player = ActorAccess(fixtures.CAMPAIGN, "guard", Role.PLAYER)
    with patch(fixtures.RANDOM) as rng:
        with pytest.raises(ContractError) as wrong_actor:
            strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
                   pending=(c.begin,), reactive_shield_actor="scout")
        with pytest.raises(ContractError) as stack:
            strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
                   pending=(c.begin,), reactive_shield_actor="guard", shield_block_actor="guard")
        with pytest.raises(ContractError) as untrusted:
            strike(c.repo, c.strike_command(), player, c.battlefield,
                   pending=(c.begin,), reactive_shield_actor="guard")
        rng.assert_not_called()
    assert wrong_actor.value.code is ErrorCode.FORBIDDEN
    assert stack.value.code is ErrorCode.INVALID_COMMAND
    assert untrusted.value.code is ErrorCode.FORBIDDEN


def test_old_combat_profiles_fail_closed_on_a_reactive_shield_event(encounter):
    c = encounter
    with patch(fixtures.RANDOM, side_effect=[4]):
        result = strike(c.repo, c.strike_command(), fixtures.GM, c.battlefield,
                        pending=(c.begin,), reactive_shield_actor="guard")
    with c.repo.transaction() as tx:
        event = next(e for e in tx.events(fixtures.CAMPAIGN) if e.event_id == result["event_id"])
    assert event.event_type == service.REACTIVE_SHIELD_STRIKE
    old_actions = {k: v for k, v in service.COMBAT_ACTIONS.items()
                   if k != service.REACTIVE_SHIELD_STRIKE}
    with patch.object(service, "COMBAT_ACTIONS", old_actions):
        with pytest.raises(ContractError, match="unsupported combat history"):
            load_combat(c.repo, fixtures.CAMPAIGN, fixtures.ENCOUNTER, c.battlefield)
