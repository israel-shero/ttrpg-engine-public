import json
import unittest
from dataclasses import replace

from ttrpg_engine.contracts import Role
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.projections import CampaignViews, ProjectionError, ViewAccess

KEY = bytes(range(32))


def event(number, *, visibility="public", kind="check", campaign="synthetic"):
    return EventEnvelope(
        1, f"internal-{number}", campaign, number, None, "hidden-name",
        "v1", number * 100, visibility, f"receipt-{number}", kind,
        {"nested": {"dc": 19, "position": [2, 5], "roll": 18}}, "Synthetic rules",
    )


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.first = event(1)
        self.hidden = event(2, visibility="secret")
        self.last = event(3, kind="check.resolved")
        self.foreign = event(4, campaign="other")
        self.unrecognized = event(5, kind="secret-npc-name")

    def views(self, *events, role=Role.PLAYER, campaign="synthetic"):
        return CampaignViews(ViewAccess(campaign, role), events, public_id_key=KEY)

    def test_public_outputs_stay_identical_with_hidden_and_foreign_events(self):
        visible = self.views(self.first, replace(self.last, sequence=2, in_world_time=200))
        mixed = self.views(self.first, self.hidden, self.last, self.foreign, self.unrecognized)
        self.assertEqual(visible.public_state(), mixed.public_state())
        self.assertEqual(visible.public_events(), mixed.public_events())
        with self.assertNoLogs():
            rendered = json.dumps(mixed.public_events() | mixed.public_state())
            for sensitive in ("hidden-name", "internal-", "receipt-", "nested", "position",
                              "world_time", '"roll"', '"dc"', "secret-npc-name"):
                self.assertNotIn(sensitive, rendered)
        self.assertEqual(self.views(self.hidden).public_state(), {"last_event": None})

    def test_public_pagination_and_receipts_use_only_visible_ids(self):
        mixed = self.views(self.first, self.hidden, self.last)
        page = mixed.public_events(limit=1)
        self.assertEqual(len(page["events"]), 1)
        self.assertEqual(page["next_cursor"], page["events"][0]["id"])
        next_page = mixed.public_events(after=page["next_cursor"], limit=1)
        self.assertIsNone(next_page["next_cursor"])
        self.assertEqual(next_page["events"][0]["id"], mixed.public_state()["last_event"])
        receipt = page["events"][0]["receipt"]
        self.assertEqual(mixed.public_receipt(receipt), {"id": receipt, "status": "recorded"})
        for invalid in ("internal-2", "receipt-2", "unknown"):
            with self.assertRaisesRegex(ProjectionError, "^Campaign view unavailable$"):
                mixed.public_events(after=invalid)
            with self.assertRaisesRegex(ProjectionError, "^Campaign view unavailable$"):
                mixed.public_receipt(invalid)
        with self.assertRaises(ProjectionError):
            mixed.public_events(limit=True)

    def test_gm_reads_are_campaign_scoped_and_role_checked(self):
        player = self.views(self.first, self.hidden, self.foreign)
        gm = self.views(self.first, self.hidden, self.foreign, role=Role.TRUSTED_GM)
        receipts = {("synthetic", "receipt-2"): {"check": {"roll": 18}, "unrelated": 42},
                    ("other", "receipt-4"): {"check": {"roll": 20}}}
        for denied in (player.gm_events, player.gm_state, lambda: player.gm_receipt("receipt-2", receipts)):
            with self.assertRaises(ProjectionError):
                denied()
        self.assertEqual(gm.gm_state(), {"campaign_id": "synthetic", "revision": 2, "world_time": 200})
        self.assertEqual(len(gm.gm_events()), 2)
        self.assertEqual(gm.gm_receipt("receipt-2", receipts)["receipt"], {"check": {"roll": 18}})
        for missing in ("receipt-1", "receipt-4"):
            with self.assertRaises(ProjectionError):
                gm.gm_receipt(missing, receipts)
        with self.assertRaises(ProjectionError):
            ViewAccess("synthetic", "trusted_gm")
        with self.assertRaises(ValueError):
            CampaignViews(ViewAccess("synthetic", Role.PLAYER), (), public_id_key=b"short")
