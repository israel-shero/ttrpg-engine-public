"""Exercise the same bounded runtime contract against both authoritative stores."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import call, patch

from tests.storage.postgres.test_parity import DisposablePostgres
from ttrpg_engine.combat.runtime_encounter import (
    ACTOR, ENCOUNTER_ID, GM, OPPONENT, PLAYER, RuntimeEncounterService,
)
from ttrpg_engine.contracts import Command, ContractError, Role
from ttrpg_engine.maps import Cell
from ttrpg_engine.security import AccessDenied, CampaignAuthorization, Membership
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository

RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"
CAMPAIGN = "synthetic-arena"
STRIDE = [[1, 2], [2, 2], [3, 2]]
STEP = [[1, 2], [2, 2]]


class Directory:
    def __init__(self):
        self.sessions = {}
        self.members = {
            GM: Membership(CAMPAIGN, GM, Role.TRUSTED_GM),
            PLAYER: Membership(CAMPAIGN, PLAYER, Role.PLAYER, frozenset({ACTOR})),
        }

    def session(self, digest):
        return self.sessions.get(digest)

    def membership(self, campaign_id, principal_id):
        return self.members.get(principal_id)


class RuntimeEncounterTests(unittest.TestCase):
    def prepare_repository(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "synthetic.sqlite"
        self.reopen = lambda: SQLiteRepository(path)

    def setUp(self):
        self.prepare_repository()
        self.repo = self.reopen()
        with self.repo.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
            tx.create_campaign("foreign")
        self.now = 1200
        self.directory = Directory()
        self.auth = CampaignAuthorization(self.directory, token_key=bytes(range(32)), clock=lambda: self.now)
        self.gm = self.login(GM)
        self.player = self.login(PLAYER)
        self.service = self.open_service()

    def open_service(self, campaign=CAMPAIGN):
        return RuntimeEncounterService(self.reopen(), self.auth, campaign_id=campaign,
                                       window_key=bytes(range(32, 64)), clock=lambda: self.now)

    def login(self, principal):
        token, session = self.auth.issue(principal)
        self.directory.sessions[session.digest] = session
        return token

    def replay(self):
        return self.open_service().project(self.gm, lambda value: value)

    def events(self):
        with self.repo.transaction() as tx:
            history = tx.events(CAMPAIGN)
            self.assertEqual(tx.campaign_revision(CAMPAIGN), len(history))
            self.assertEqual([e.sequence for e in history], list(range(1, len(history) + 1)))
            return history

    def submit(self, token, request, action, path=None):
        args = dict(request_id=request, window=self.service.window(token), action=action, path=path)
        self.assertEqual(self.service.execute(token, **args), {"status": "committed", "action": action})
        return args

    def start(self, *, opponent_first=False):
        with patch(RANDOM, side_effect=[0, 18] if opponent_first else [18, 0]) as draw:
            args = self.submit(self.gm, "initiative", "start")
            self.assertEqual(draw.call_args_list, [call(20), call(20)])
        with patch(RANDOM) as draw:
            self.submit(self.gm, "first", "advance")
            draw.assert_not_called()
        return args

    def test_initiative_standalone_movement_turns_and_end_survive_restart(self):
        self.assertIsNone(self.service.window(self.player))
        start = self.start()
        with self.repo.transaction() as tx:
            event = tx.events(CAMPAIGN)[0]
            self.assertEqual(event.payload["encounter_id"], ENCOUNTER_ID)
            rolls = tx.receipt(CAMPAIGN, event.receipt_id)["initiative"]
            self.assertEqual({k: r["total"] for k, r in rolls.items()}, {ACTOR: 25, OPPONENT: 5})
            self.assertEqual(event.payload["initiative"], {ACTOR: 25, OPPONENT: 5})
        with patch(RANDOM) as draw:
            initial = self.replay().combat
            self.assertEqual(initial.encounter.current_actor, ACTOR)
            self.assertEqual(initial.encounter.combatant(ACTOR).actions, 3)
            with self.assertRaises(TypeError):
                initial.fighters[ACTOR] = initial.fighters[OPPONENT]
            with self.assertRaises(TypeError):
                initial.fighters[ACTOR].weapons["fake"] = None
            stride = self.submit(self.player, "move", "stride", STRIDE)
            moved = self.replay().combat
            self.assertEqual(moved.grid.positions[ACTOR], Cell(3, 2))
            self.assertEqual(moved.encounter.combatant(ACTOR).actions, 2)
            self.submit(self.player, "step", "step", [[3, 2], [3, 3]])
            self.assertEqual(self.replay().combat.grid.positions[ACTOR], Cell(3, 3))
            self.assertEqual(self.replay().combat.encounter.combatant(ACTOR).actions, 1)
            turn = self.submit(self.gm, "next", "advance")
            self.assertIsNone(self.service.window(self.player))
            self.assertEqual(self.replay().combat.encounter.current_actor, OPPONENT)
            self.submit(self.gm, "guard-step", "step", [[4, 2], [4, 3]])
            self.assertEqual(self.replay().combat.encounter.combatant(OPPONENT).actions, 2)
            self.submit(self.gm, "wrap", "advance")
            encounter = self.replay().combat.encounter
            self.assertEqual((encounter.current_actor, encounter.round_number), (ACTOR, 2))
            self.assertEqual(encounter.combatant(ACTOR).actions, 3)
            end = self.submit(self.gm, "end", "conclude")
            self.assertTrue(self.replay().combat.encounter.ended)
            self.assertIsNone(self.service.window(self.gm))
            self.assertIsNone(self.service.window(self.player))
            self.now += 180
            for token, args in [(self.gm, start), (self.player, stride), (self.gm, turn), (self.gm, end)]:
                self.assertEqual(self.open_service().execute(token, **args),
                                 {"status": "committed", "action": args["action"]})
                with self.assertRaises(ContractError):
                    self.service.execute(token, **(args | {"request_id": "new"}))
            draw.assert_not_called()
        history = self.events()
        self.assertEqual(len(history), 8)
        self.assertTrue(all(e.visibility == "secret" for e in history))
        self.assertTrue(all(e.receipt_id is None for e in history[1:]))
        with self.repo.transaction() as tx:
            for event, request in zip(history[1:], ("first", "move", "step", "next", "guard-step", "wrap", "end"),
                                      strict=True):
                stored = tx.completed_command(CAMPAIGN, request)
                self.assertEqual(stored["result"], {"status": "committed", "event_id": event.event_id,
                                                     "revision": event.sequence})

    def test_strike_receipt_damage_map_off_guard_exhaustion_and_expiry(self):
        self.start()
        self.submit(self.player, "approach", "stride", STRIDE)
        with patch(RANDOM, side_effect=[19, 2, 0]) as draw:
            strike = self.submit(self.player, "critical", "strike")
            self.assertEqual(draw.call_args_list, [call(20), call(6)])
            state = self.replay().combat
            self.assertEqual(state.fighters[OPPONENT].hp, 14)
            self.assertEqual(state.sword_off_guard, {(OPPONENT, ACTOR)})
            self.assertEqual(state.encounter.combatant(ACTOR).actions, 1)
            last = self.service.window(self.player)
            self.submit(self.player, "miss", "strike")
            self.assertEqual(draw.call_args_list, [call(20), call(6), call(20)])
        with self.repo.transaction() as tx:
            critical, miss = tx.events(CAMPAIGN)[-2:]
            self.assertNotEqual(critical.receipt_id, miss.receipt_id)
            receipt = tx.receipt(CAMPAIGN, critical.receipt_id)
            self.assertEqual(receipt["event_hash"], critical.event_hash())
            self.assertEqual(receipt["damage"][0]["amount"], 10)
            missed = tx.receipt(CAMPAIGN, miss.receipt_id)
            self.assertEqual(missed["attack"]["breakdown"]["total_modifier"], 3)
            self.assertEqual(missed["attack"]["dc"], 14)
            self.assertEqual(missed["damage"], [])
        with patch(RANDOM) as draw:
            self.assertEqual(self.replay().combat.encounter.combatant(ACTOR).actions, 0)
            self.assertIsNone(self.service.window(self.player))
            with self.assertRaises(ContractError):
                self.service.execute(self.player, request_id="fourth", action="strike", window=last)
            self.now += 180
            self.assertEqual(self.open_service().execute(self.player, **strike),
                             {"status": "committed", "action": "strike"})
            self.assertEqual(len(self.events()), 5)
            self.submit(self.gm, "guard", "advance")
            self.assertTrue(self.replay().combat.sword_off_guard)
            self.submit(self.gm, "round2", "advance")
            state = self.replay().combat
            self.assertFalse(state.sword_off_guard)
            self.assertNotIn(ACTOR, state.attacks)
            self.assertEqual(state.fighters[OPPONENT].hp, 14)
            draw.assert_not_called()

    def test_opponent_uses_same_rules_and_zero_hp_only_allows_conclusion(self):
        self.start(opponent_first=True)
        self.assertIsNone(self.service.window(self.player))
        self.submit(self.gm, "approach", "stride", [[4, 2], [3, 2], [2, 2]])
        with patch(RANDOM, side_effect=[19, 5, 19, 5]):
            self.submit(self.gm, "first-hit", "strike")
            self.submit(self.gm, "second-hit", "strike")
        with patch(RANDOM) as draw:
            self.assertEqual(self.replay().combat.fighters[ACTOR].hp, 0)
            for action in ("advance", "strike", "start"):
                with self.assertRaises(ContractError):
                    self.submit(self.gm, "blocked", action)
            self.submit(self.gm, "done", "conclude")
            self.assertTrue(self.replay().combat.encounter.ended)
            draw.assert_not_called()

    def test_window_and_declaration_rejections_leave_no_history(self):
        gm_window = self.service.window(self.gm)
        self.assertRegex(gm_window, r"^[0-9a-f]{64}$")
        with patch(RANDOM) as draw:
            with self.assertRaises(ContractError):
                self.service.execute(self.player, action="start", request_id="bad", window=gm_window)
            self.now += 120
            with self.assertRaises(ContractError):
                self.service.execute(self.gm, action="start", request_id="bad", window=gm_window)
            draw.assert_not_called()
            self.assertEqual(self.events(), ())
        self.start()
        window = self.service.window(self.player)
        before = self.events()
        with patch(RANDOM) as draw:
            for action, path in [
                ("start", None), ("advance", None), ("conclude", None), ("cast", None),
                ("strike", None), ("strike", STRIDE), ("step", STRIDE), ("stride", None),
                ("stride", [[1, 2], [2, True]]), ("step", [[1, 2], [99, 2]]),
                ("stride", [[1, 2], [4, 2]]), ("step", [[2, 2], [3, 2]]),
                ("stride", [*STRIDE, [4, 2]]),
            ]:
                with self.subTest(action=action, path=path), self.assertRaisesRegex(
                    ContractError, "^encounter action unavailable$",
                ):
                    self.service.execute(self.player, request_id="bad", action=action, path=path, window=window)
            with self.assertRaises(ContractError):
                self.service.execute(self.gm, request_id="wrong-turn", action="step",
                                     path=[[4, 2], [4, 3]], window=self.service.window(self.gm))
            with self.assertRaises(ContractError):
                self.service.execute(self.player, request_id="foreign", action="step", path=STEP,
                                     window=self.service.window(self.gm))
            self.assertEqual(self.events(), before)
            with self.repo.transaction() as tx:
                self.assertIsNone(tx.completed_command(CAMPAIGN, "bad"))
            original = self.submit(self.player, "good", "step", STEP)
            for change in ({"action": "stride"}, {"path": [[1, 2], [1, 3]]},
                           {"window": self.service.window(self.player)}, {"request_id": "fresh"}):
                with self.assertRaises(ContractError):
                    self.service.execute(self.player, **(original | change))
            self.assertEqual(len(self.events()), 3)
            draw.assert_not_called()

    def test_current_authentication_and_ownership_even_for_retries(self):
        self.start()
        original = self.submit(self.player, "move", "stride", STRIDE)
        self.now += 180
        with patch(RANDOM) as draw:
            with self.assertRaises(ContractError):
                self.service.execute(self.gm, **original)
            with self.assertRaises(AccessDenied):
                self.open_service("foreign").execute(self.player, **original)
            member = self.directory.members[PLAYER]
            for change in ({"actor_ids": frozenset({"other"})}, {"role": Role.TRUSTED_GM},
                           {"campaign_id": "foreign"}, {"principal_id": "foreign"}):
                self.directory.members[PLAYER] = replace(member, **change)
                with self.assertRaises(AccessDenied):
                    self.service.execute(self.player, **original)
            self.directory.members[PLAYER] = member
            self.directory.members["other"] = replace(member, principal_id="other")
            for token in ("", self.login("other")):
                with self.assertRaises(AccessDenied):
                    self.service.execute(token, **original)
            self.directory.sessions.clear()
            with self.assertRaises(AccessDenied):
                self.service.execute(self.player, **original)
            self.player = self.login(PLAYER)
            self.assertEqual(self.service.execute(self.player, **original)["status"], "committed")
            self.now += 3600
            with self.assertRaises(AccessDenied):
                self.service.execute(self.player, **original)
            self.assertEqual(len(self.events()), 3)
            draw.assert_not_called()

    def test_window_binding_and_revocation_while_waiting_for_campaign(self):
        original = self.directory.members[GM]
        args = dict(request_id="begin", window=self.service.window(self.gm), action="start")
        self.directory.members[GM] = replace(original, campaign_id="foreign")
        other = self.open_service("foreign")
        with patch(RANDOM) as draw:
            self.assertNotEqual(other.window(self.gm), args["window"])
            with self.assertRaises(ContractError):
                other.execute(self.gm, **args)
            self.directory.members[GM] = original
            with self.repo.transaction() as tx:
                self.assertEqual(tx.events("foreign"), ())
                transaction = type(tx)
            lock = transaction.current_runtime_grant

            def revoke(tx, campaign):
                pending = lock(tx, campaign)
                self.directory.members.pop(GM)
                return pending

            with patch.object(transaction, "current_runtime_grant", revoke):
                with self.assertRaises(AccessDenied):
                    self.service.execute(self.gm, **args)
            self.assertEqual(self.events(), ())
            draw.assert_not_called()

    def test_failed_commit_rolls_back_entire_movement_and_window_remains_usable(self):
        self.start()
        args = dict(request_id="retry", window=self.service.window(self.player), action="stride", path=STRIDE)
        before = self.events()
        with self.repo.transaction() as tx:
            transaction = type(tx)
        write = transaction.commit_event_result

        def fail_after_write(tx, *values):
            write(tx, *values)
            raise RuntimeError("synthetic abort")

        with patch(RANDOM) as draw:
            with patch.object(transaction, "commit_event_result", fail_after_write):
                with self.assertRaisesRegex(RuntimeError, "synthetic abort"):
                    self.service.execute(self.player, **args)
            self.assertEqual(self.events(), before)
            self.assertIsNone(self.repo.get_idempotency_record(CAMPAIGN, "retry"))
            self.assertEqual(self.replay().combat.grid.positions[ACTOR], Cell(1, 2))
            self.open_service().execute(self.player, **args)
            self.assertEqual(self.replay().combat.encounter.combatant(ACTOR).actions, 2)
            self.assertEqual(self.replay().combat.grid.positions[ACTOR], Cell(3, 2))
            draw.assert_not_called()

    def race(self, token, *requests):
        barrier = Barrier(len(requests), timeout=10)
        services = [self.open_service() for _ in requests]

        def run(service, args):
            barrier.wait()
            try:
                return service.execute(token, **args)
            except ContractError:
                return None

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(run, services, requests))

    def test_concurrent_initiative_strike_and_competing_choices(self):
        start = dict(request_id="start", action="start", window=self.service.window(self.gm))
        with patch(RANDOM, side_effect=[16, 2]) as draw:
            self.assertEqual(self.race(self.gm, start, start),
                             [{"status": "committed", "action": "start"}] * 2)
            self.assertEqual(draw.call_count, 2)
        self.submit(self.gm, "turn", "advance")
        self.submit(self.player, "move", "stride", STRIDE)
        strike = dict(request_id="hit", action="strike", window=self.service.window(self.player))
        with patch(RANDOM, side_effect=[10, 2]) as draw:
            self.assertEqual(self.race(self.player, strike, strike),
                             [{"status": "committed", "action": "strike"}] * 2)
            self.assertEqual(draw.call_count, 2)
        self.assertEqual(self.replay().combat.fighters[OPPONENT].hp, 19)
        strike.update(request_id="a", window=self.service.window(self.player))
        with patch(RANDOM, side_effect=[0]) as draw:
            results = self.race(self.player, strike, strike | {"request_id": "b"})
            self.assertEqual(results.count(None), 1)
            draw.assert_called_once_with(20)
        self.assertEqual(len(self.events()), 5)
        self.assertEqual(self.replay().combat.encounter.combatant(ACTOR).actions, 0)
        with self.repo.transaction() as tx:
            records = [tx.completed_command(CAMPAIGN, r) for r in ("start", "turn", "move", "hit", "a", "b")]
            commands = [r["command"] for r in records if r]
            for field in ("intent_id", "action_id", "request_id"):
                self.assertEqual(len({c[field] for c in commands}), 5)

    def test_conflicting_intent_or_action_slot_denied_before_draw(self):
        self.start()
        self.submit(self.player, "approach", "stride", STRIDE)
        args = dict(request_id="swing", action="strike", window=self.service.window(self.player))
        with self.repo.transaction() as tx:
            transaction = type(tx)
        reserve = transaction.reserve
        attempts = []

        def collide(tx, command):
            attempts.append(command)
            # Simulate another request holding just one of the two stable identities.
            changed = "action_id" if len(attempts) == 1 else "intent_id"
            other = Command.from_mapping(command.to_mapping() | {"request_id": "competing", changed: "different"})
            self.assertIsNone(reserve(tx, other))
            return reserve(tx, command)

        with patch.object(transaction, "reserve", collide), patch(RANDOM) as draw:
            for _ in range(2):
                with self.assertRaises(ContractError):
                    self.open_service().execute(self.player, **args)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0], attempts[1])
            self.assertEqual(len(self.events()), 3)
            draw.assert_not_called()
        with patch(RANDOM, return_value=0) as draw:
            self.service.execute(self.player, **args)
            draw.assert_called_once_with(20)

    def test_legacy_turn_receipt_replays_unchanged_alongside_new_movement(self):
        with patch(RANDOM, side_effect=[15, 1]):
            self.submit(self.gm, "old-start", "start")
        with self.repo.transaction() as tx:
            transaction = type(tx)

        def legacy_write(tx, command, event, result):
            # Reconstruct DB-03's predecessor format only in this synthetic history.
            payload = dict(event.payload)
            resolution = dict(payload.pop("resolution"))
            legacy = replace(event, payload=payload, receipt_id="old-turn")
            result.pop("revision")
            result["receipt_id"] = legacy.receipt_id
            tx.commit_outcome(command, legacy, resolution | {"event_hash": legacy.event_hash()}, result)

        with patch(RANDOM) as draw:
            with patch.object(transaction, "commit_event_result", legacy_write):
                turn = self.submit(self.gm, "old-begin", "advance")
            old = self.events()
            self.service = self.open_service()
            self.submit(self.player, "move", "step", STEP)
            self.assertEqual(self.replay().combat.encounter.combatant(ACTOR).actions, 2)
            self.now += 120
            self.assertEqual(self.service.execute(self.gm, **turn), {"status": "committed", "action": "advance"})
            self.assertEqual(self.events()[:2], old)
            with self.repo.transaction() as tx:
                self.assertEqual(tx.receipt(CAMPAIGN, "old-turn")["event_hash"], old[1].event_hash())
                self.assertIsNone(tx.events(CAMPAIGN)[-1].receipt_id)
            draw.assert_not_called()


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "requires disposable PostgreSQL")
class PostgresRuntimeEncounterTests(DisposablePostgres, RuntimeEncounterTests):
    def prepare_repository(self):
        self.setup_postgres()
        self.reopen = lambda: PostgresRepository(self.connect, schema=self.schema, migrate=False)
