import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService, Followup
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository

CAMPAIGN = "synthetic"
GM = ActorAccess(CAMPAIGN, "gm", Role.TRUSTED_GM)
PLAYER = ActorAccess(CAMPAIGN, "owner", Role.PLAYER)
FOREIGN = ActorAccess("other", "owner", Role.PLAYER)
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"


def grant(**changes):
    return ActionSlot(**({
        "campaign_id": CAMPAIGN, "actor_id": "scout", "owner_id": "owner", "target_id": "target",
        "action_id": "slot-1", "intent_id": "intent-1", "expected_revision": 0,
        "visibility": Visibility.PUBLIC, "dc": 15, "modifier": 0, "action_budget": 1,
    } | changes))


def command(slot, **changes):
    return Command.from_mapping({
        "schema_version": 1, "campaign_id": slot.campaign_id, "request_id": "request-1",
        "intent_id": slot.intent_id, "action_id": slot.action_id,
        "expected_revision": slot.expected_revision, "action": "pf2e.check",
        "actor_id": slot.actor_id, "target_id": slot.target_id, "visibility": slot.visibility.value,
        "rules_version": PF2E_REMASTER_RULES_VERSION, "parameters": {},
    } | changes)


class CommandServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "campaign.sqlite"
        self.repository = SQLiteRepository(self.path)
        self.service = CommandService(self.repository)
        with self.repository.transaction() as tx:
            tx.create_campaign(CAMPAIGN)

    def declare(self, slot=None, access=GM, **changes):
        slot = grant() if slot is None else slot
        return self.service.declare(command(slot, **changes), slot, access)

    def test_followup_binding_and_reopen_retry(self):
        declared = self.declare(grant(followup=Followup.HEALING))
        with patch(RANDOM, side_effect=[17, 3]) as rng:
            result = self.service.resolve(declared, GM)
            self.assertEqual([call.args for call in rng.call_args_list], [(20,), (6,)])
        reopened = CommandService(SQLiteRepository(self.path))
        with patch(RANDOM) as rng:
            self.assertEqual(reopened.resolve(declared, GM), result)
            self.assertEqual(reopened.resolve(declared, PLAYER), {"status": "committed"})
            with self.assertRaises(ContractError) as error:
                reopened.resolve(replace(declared, slot=replace(declared.slot, dc=18)), GM)
            self.assertEqual(error.exception.code, ErrorCode.REQUEST_CONFLICT)
            rng.assert_not_called()
        with self.repository.transaction() as tx:
            (event,) = tx.events(CAMPAIGN)
            receipt = tx.receipt(CAMPAIGN, result["receipt_id"])
            followup = receipt["followup"]
            self.assertEqual(followup["parent_receipt_id"], event.receipt_id)
            self.assertEqual(followup["action_id"], declared.command.action_id)
            self.assertEqual(followup["trigger"], "success")
            self.assertEqual(followup["effect"], {
                "kind": "healing", "target_id": "target", "amount": 4,
            })
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)

    def test_failed_check_has_no_damage_draw(self):
        declared = self.declare(grant(followup=Followup.DAMAGE))
        with patch(RANDOM, return_value=7) as rng:
            result = self.service.resolve(declared, GM)
            rng.assert_called_once_with(20)
        with self.repository.transaction() as tx:
            self.assertNotIn("followup", tx.receipt(CAMPAIGN, result["receipt_id"]))
            self.assertIsNone(tx.events(CAMPAIGN)[0].payload["effect"])

    def test_unauthorized_mismatched_and_forged_declarations_draw_nothing(self):
        slot = grant(visibility=Visibility.SECRET)
        declared = self.declare(slot)
        with patch(RANDOM) as rng:
            for access in (PLAYER, FOREIGN, replace(PLAYER, principal_id="somebody-else")):
                with self.assertRaises(ContractError) as error:
                    self.service.resolve(declared, access)
                self.assertEqual(error.exception.code, ErrorCode.FORBIDDEN)
            for fields in (
                {"actor_id": "other"}, {"target_id": "other"}, {"action_id": "other"},
                {"intent_id": "other"}, {"action": "set_hp"},
                {"parameters": {"receipt_id": "forged-or-reused"}},
                {"parameters": {"die": 20}},
            ):
                with self.subTest(fields=fields), self.assertRaises(ContractError):
                    self.declare(**fields)
            for invalid in (
                grant(dc=True), grant(modifier=True), grant(cost=0),
                grant(target_id=None, followup=Followup.DAMAGE),
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ContractError):
                    self.declare(invalid)
            rng.assert_not_called()

    def test_stale_semantic_conflict_and_budget_do_not_draw(self):
        with patch(RANDOM, return_value=10):
            self.service.resolve(self.declare(), GM)
        with patch(RANDOM) as rng:
            for slot, key, code in (
                (grant(), "request-2", ErrorCode.STALE_REVISION),
                (grant(action_id="slot-2", intent_id="intent-2", expected_revision=1),
                 "request-1", ErrorCode.REQUEST_CONFLICT),
                (grant(expected_revision=1), "request-2", ErrorCode.ACTION_CONFLICT),
                (grant(action_id="slot-2", intent_id="intent-2", expected_revision=1),
                 "request-2", ErrorCode.ACTION_CONFLICT),
            ):
                with self.subTest(key=key, slot=slot), self.assertRaises(ContractError) as error:
                    self.service.resolve(self.declare(slot, request_id=key), GM)
                self.assertEqual(error.exception.code, code)
            rng.assert_not_called()

    def test_failed_followup_roll_drops_reservation_and_state(self):
        declared = self.declare(grant(followup=Followup.DAMAGE))
        with patch(RANDOM, side_effect=[18, OSError("synthetic RNG fault")]):
            with self.assertRaisesRegex(OSError, "synthetic RNG fault"):
                self.service.resolve(declared, GM)
        with self.repository.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 0)
            self.assertEqual(tx.events(CAMPAIGN), ())
        with patch(RANDOM, side_effect=[18, 0]):
            result = self.service.resolve(
                self.declare(grant(followup=Followup.DAMAGE), request_id="after-fault"), GM,
            )
        self.assertEqual(result["status"], "committed")

    def test_concurrent_retries_draw_once(self):
        declared = self.declare(access=PLAYER)
        barrier = Barrier(2, timeout=5)

        def resolve():
            barrier.wait()
            return self.service.resolve(declared, GM)

        with patch(RANDOM, return_value=17) as rng, ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(resolve)
            b = pool.submit(resolve)
            self.assertEqual(a.result(), b.result())
            rng.assert_called_once_with(20)
