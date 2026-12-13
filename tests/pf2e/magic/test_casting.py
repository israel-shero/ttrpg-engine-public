from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.rulesets.pf2e.magic import (
    CastingMode,
    CastingState,
    CastContext,
    CastIntent,
    Damage,
    Defense,
    MagicError,
    RepertoireSpell,
    Slot,
    Spell,
    SpellKind,
    SpellTarget,
    Tradition,
    daily_prepare,
    refocus,
    resolve_cast,
)
from ttrpg_engine.rulesets.pf2e.magic.casting import CAST_ACTION
from ttrpg_engine.rulesets.pf2e.magic.service import (
    CastingCheckpoint,
    apply_cast_expenditure,
    cast_spell,
)
from ttrpg_engine.storage.sqlite import SQLiteRepository, Transaction

DRAW = "ttrpg_engine.randomness.dice.secrets.randbelow"
ARCANE = frozenset({Tradition.ARCANE})
PULSE = Spell("test-pulse", ARCANE, SpellKind.SLOT, 1, 2, 30, Defense.REFLEX,
              Damage("force", 1, 6, added_dice=1, interval=2), basic_save=True)
SPARK = Spell("test-spark", ARCANE, SpellKind.CANTRIP, 1, 1, 20, Defense.AC,
              Damage("electricity", 1, 4, added_dice=1))
BEAM = Spell("test-beam", ARCANE, SpellKind.FOCUS, 1, 2, 30, Defense.WILL,
             Damage("fire", 1, 6, added_dice=1), save_damage=(4, 2, 0, 0))
SPELLS = {spell.spell_id: spell for spell in (PULSE, SPARK, BEAM)}
OTHER = "test-other"
STATE = CastingState(
    Tradition.ARCANE, CastingMode.PREPARED, 5,
    slots=(Slot("slot-3", 3, PULSE.spell_id), Slot("empty", 1)),
    cantrips=frozenset({SPARK.spell_id}), cantrip_limit=1,
    prepared_access=frozenset({PULSE.spell_id, SPARK.spell_id, OTHER}),
    focus_spells=frozenset({BEAM.spell_id}), focus_points=1, focus_maximum=2,
)
TARGET = SpellTarget("test-target", 20, 20, 0, 5, 5)
CONTEXT = CastContext(STATE, TARGET, 3, spell_attack=11, spell_dc=20)
PULSE_INTENT = CastIntent(PULSE.spell_id, TARGET.actor_id, "slot-3")
SPARK_INTENT = CastIntent(SPARK.spell_id, TARGET.actor_id)
BEAM_INTENT = CastIntent(BEAM.spell_id, TARGET.actor_id)


class TestCasting(TestCase):
    def test_basic_save_all_degrees_and_odd_damage(self):
        # At rank 3, the two dice yield 3 + 4. A successful save rounds down.
        cases = ((0, "critical_failure", 14), (11, "failure", 7),
                 (14, "success", 3), (19, "critical_success", 0))
        for die, degree, damage in cases:
            with self.subTest(degree=degree), patch(DRAW, side_effect=[die, 2, 3]) as draw:
                cast = resolve_cast(PULSE_INTENT, CONTEXT, SPELLS)
                self.assertEqual((cast.rank, cast.action.cost), (3, 2))
                self.assertEqual(cast.check.final_degree, degree)
                self.assertEqual(cast.damage, damage)
                self.assertEqual(draw.call_count, 3 if damage else 1)
                updated = cast.resource.apply(STATE)
                self.assertTrue(updated.slots[0].spent)
                with self.assertRaisesRegex(MagicError, "unspent"):
                    cast.resource.apply(updated)

    def test_attack_and_cantrip_rank_independent_of_slots(self):
        context = replace(CONTEXT, state=replace(STATE, slots=(), level=6))
        for rolls, expected in (([1], 0), ([10, 0, 1, 2], 6), ([19, 0, 1, 2], 12)):
            with self.subTest(rolls=rolls), patch(DRAW, side_effect=rolls) as draw:
                cast = resolve_cast(SPARK_INTENT, context, SPELLS)
                self.assertTrue(cast.attack)
                self.assertEqual(cast.rank, 3)
                self.assertEqual(cast.damage, expected)
                self.assertEqual(draw.call_count, len(rolls))
                self.assertIs(cast.resource.apply(context.state), context.state)

    def test_focus_nonbasic_save_and_disruption(self):
        with patch(DRAW, side_effect=[14]) as draw:
            cast = resolve_cast(BEAM_INTENT, CONTEXT, SPELLS)
            self.assertEqual(cast.check.final_degree, "success")
            self.assertIsNone(cast.damage_roll)
            self.assertEqual(draw.call_count, 1)
        with patch(DRAW) as draw:
            cast = resolve_cast(BEAM_INTENT, replace(CONTEXT, disrupted=True), SPELLS)
            self.assertTrue(cast.disrupted)
            self.assertIsNone(cast.check)
            self.assertEqual(cast.damage, 0)
            state = cast.resource.apply(STATE)
            self.assertEqual(state.focus_points, 0)
            with self.assertRaisesRegex(MagicError, "focus spell"):
                resolve_cast(BEAM_INTENT, replace(CONTEXT, state=state), SPELLS)
            draw.assert_not_called()

    def test_rejects_unsupported_ineligible_and_illegal_casts_before_roll(self):
        examples = [
            (replace(PULSE_INTENT, spell_id="unknown"), CONTEXT, "unsupported spell"),
            (PULSE_INTENT, replace(CONTEXT, state=replace(STATE, tradition=Tradition.PRIMAL)),
             "tradition"),
            (replace(PULSE_INTENT, slot_id="empty"), CONTEXT, "not prepared"),
            (replace(PULSE_INTENT, slot_id=None), CONTEXT, "unspent slot"),
            (PULSE_INTENT, replace(CONTEXT, actions_remaining=1), "insufficient actions"),
            (PULSE_INTENT, replace(CONTEXT, target=replace(TARGET, distance_feet=31)),
             "target unavailable"),
            (PULSE_INTENT, replace(CONTEXT, target=replace(TARGET, targetable=False)),
             "target unavailable"),
            (replace(PULSE_INTENT, target_id="test-unavailable"), CONTEXT, "target unavailable"),
            (replace(SPARK_INTENT, slot_id="slot-3"), CONTEXT, "automatically heightened"),
            (SPARK_INTENT, replace(CONTEXT, state=replace(STATE, cantrips=frozenset())),
             "cantrip is unavailable"),
        ]
        with patch(DRAW) as draw:
            for intent, context, message in examples:
                with self.subTest(message=message), self.assertRaisesRegex(MagicError, message):
                    resolve_cast(intent, context, SPELLS)
            draw.assert_not_called()

    def test_spontaneous_casting_uses_learned_rank_or_signature(self):
        state = CastingState(
            Tradition.ARCANE, CastingMode.SPONTANEOUS, 7,
            slots=(Slot("slot-1", 1), Slot("slot-3", 3), Slot("slot-4", 4)),
            repertoire=(RepertoireSpell(PULSE.spell_id, 3),),
        )
        context = replace(CONTEXT, state=state, disrupted=True)
        cast = resolve_cast(PULSE_INTENT, context, SPELLS)
        self.assertEqual(cast.rank, 3)
        for slot_id, rank in (("slot-1", 1), ("slot-4", 4)):
            with self.assertRaisesRegex(MagicError, "repertoire rank"):
                resolve_cast(replace(PULSE_INTENT, slot_id=slot_id), context, SPELLS)
            signature = replace(state, repertoire=(RepertoireSpell(PULSE.spell_id, 3, True),))
            cast = resolve_cast(replace(PULSE_INTENT, slot_id=slot_id),
                                replace(context, state=signature), SPELLS)
            self.assertEqual(cast.rank, rank)

    def test_daily_preparation_and_refocus(self):
        state = replace(STATE, slots=(replace(STATE.slots[0], spent=True), STATE.slots[1]))
        prepared = daily_prepare(state, SPELLS, day=1,
                                 prepared_slots={"empty": PULSE.spell_id})
        self.assertEqual(prepared.slots, (Slot("slot-3", 3), Slot("empty", 1, PULSE.spell_id)))
        self.assertEqual(prepared.focus_points, 2)
        for selection in ({"unknown": PULSE.spell_id}, {"empty": OTHER},
                          {"empty": SPARK.spell_id}, {"empty": BEAM.spell_id}):
            with self.subTest(selection=selection), self.assertRaises(MagicError):
                daily_prepare(state, SPELLS, day=1, prepared_slots=selection)
        with self.assertRaisesRegex(MagicError, "already applied"):
            daily_prepare(prepared, SPELLS, day=1)
        with self.assertRaisesRegex(MagicError, "Refocus"):
            refocus(prepared, started_at=0, ended_at=10)
        refreshed = refocus(replace(prepared, focus_points=0), started_at=0, ended_at=10)
        self.assertEqual(refreshed.focus_points, 1)
        for start, end in ((0, 10), (5, 15), (10, 19)):
            with self.assertRaisesRegex(MagicError, "Refocus"):
                refocus(refreshed, started_at=start, ended_at=end)
        self.assertEqual(refocus(refreshed, started_at=10, ended_at=20).focus_points, 2)
        spontaneous = CastingState(Tradition.ARCANE, CastingMode.SPONTANEOUS, 1,
                                   slots=(Slot("spontaneous", 1, spent=True),))
        self.assertFalse(daily_prepare(spontaneous, SPELLS, day=1).slots[0].spent)
        with self.assertRaises(MagicError):
            daily_prepare(spontaneous, SPELLS, day=1, prepared_slots={})


class TestCastTransaction(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repository = SQLiteRepository(Path(directory.name) / "magic.sqlite")
        self.access = ActorAccess("test-campaign", "test-gm", Role.TRUSTED_GM)
        with self.repository.transaction() as tx:
            tx.create_campaign(self.access.campaign_id)

    def command(self, intent=PULSE_INTENT, revision=0, **changes):
        return Command.from_mapping({
            "schema_version": 1,
            "campaign_id": self.access.campaign_id,
            "request_id": f"request-{revision}",
            "intent_id": f"intent-{revision}",
            "action_id": f"action-{revision}",
            "action": CAST_ACTION,
            "expected_revision": revision,
            "actor_id": "test-caster",
            "target_id": intent.target_id,
            "rules_version": PF2E_REMASTER_RULES_VERSION,
            "visibility": "secret",
            "parameters": {"entry_id": "test-entry", "spell_id": intent.spell_id,
                           "slot_id": intent.slot_id},
        } | changes)

    def cast(self, command, context=CONTEXT, action_revision=0):
        return cast_spell(self.repository, command, self.access, SPELLS,
                          lambda *_: CastingCheckpoint(context, action_revision=action_revision))

    def test_concurrent_retry_replays_spent_slot_without_rerolling(self):
        command = self.command()
        with patch(DRAW, side_effect=[11, 2, 3]) as draw, ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(self.cast, (command, command)))
            self.assertEqual(draw.call_count, 3)
        self.assertEqual(results[0], results[1])
        with patch(DRAW) as draw, self.repository.transaction() as tx:
            history = tx.events(self.access.campaign_id)
            self.assertEqual(len(history), 1)
            event = history[0]
            self.assertEqual(event.payload["damage"], 7)
            self.assertEqual(tx.receipt(command.campaign_id, event.receipt_id)["damage_roll"]["total"], 7)
            state = apply_cast_expenditure(STATE, event, actor_id=command.actor_id, entry_id="test-entry")
            self.assertTrue(state.slots[0].spent)
            draw.assert_not_called()
        with patch(DRAW) as draw:
            with self.assertRaisesRegex(ContractError, "unspent slot"):
                self.cast(self.command(revision=1), action_revision=1)
            with self.assertRaisesRegex(ContractError, "insufficient actions"):
                self.cast(self.command(BEAM_INTENT, revision=1))
            draw.assert_not_called()

    def test_interruption_persists_spend_and_authorization_precedes_retry(self):
        command = self.command(BEAM_INTENT)
        with patch(DRAW) as draw:
            result = self.cast(command, replace(CONTEXT, disrupted=True))
            self.assertTrue(result["disrupted"])
            with self.assertRaisesRegex(ContractError, "focus spell unavailable"):
                self.cast(self.command(BEAM_INTENT, revision=1), action_revision=1)
            player = replace(self.access, role=Role.PLAYER)
            with self.assertRaises(ContractError) as forbidden:
                cast_spell(self.repository, command, player, SPELLS,
                           lambda *_: CastingCheckpoint(CONTEXT))
            self.assertEqual(forbidden.exception.code, ErrorCode.FORBIDDEN)
            draw.assert_not_called()

    def test_reservation_rolls_back_and_rejects_changed_or_stale_intent(self):
        command = self.command()
        with (patch(DRAW, side_effect=[11, 2, 3]),
              patch.object(Transaction, "commit_outcome", side_effect=RuntimeError("failed"))):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.cast(command)
        with self.repository.transaction() as tx:
            self.assertEqual(tx.events(command.campaign_id), ())
        with patch(DRAW, side_effect=[11, 2, 3]):
            self.cast(command)
        with patch(DRAW) as draw:
            for conflicting, code in (
                (self.command(SPARK_INTENT), ErrorCode.REQUEST_CONFLICT),
                (self.command(request_id="fresh"), ErrorCode.STALE_REVISION),
                (self.command(revision=1, action_id=command.action_id), ErrorCode.ACTION_CONFLICT),
            ):
                with self.assertRaises(ContractError) as conflict:
                    self.cast(conflicting)
                self.assertEqual(conflict.exception.code, code)
            draw.assert_not_called()
