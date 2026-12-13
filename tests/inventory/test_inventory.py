import json
import unittest
from dataclasses import replace

from ttrpg_engine.inventory import (
    Account,
    Durability,
    Handoff,
    Inventory,
    Item,
    Placement,
    Trade,
    TradeStatus,
)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.state = Inventory(
            (Account("porter", 95, strength=0), Account("shop", 25)),
            (
                Item("supply", "shop", "marker", quantity=6, bulk_tenths=1),
                Item("case", "shop", "case", capacity_tenths=20, bulk_tenths=2),
                Item("insert", "shop", "insert", capacity_tenths=10, bulk_tenths=2,
                     placement=Placement.STOWED, container_id="case"),
                Item("map", "shop", "map", bulk_tenths=8,
                     placement=Placement.STOWED, container_id="insert"),
                Item("shield", "porter", "shield", durability=Durability(5, 20, 10, 20)),
                Item("pole", "porter", "weapon", hold_hands=2,
                     durability=Durability(3, 12, 6, 12)),
            ),
        )

    def test_reserve_split_and_commit_purchase_after_reload(self):
        trade = Trade(
            "order", "porter", "shop", from_second=(Handoff("supply", 2, "sold"),),
            copper_from_first=34,
        )
        reserved = self.state.reserve(trade)
        self.assertEqual(reserved.items, self.state.items)
        self.assertEqual(reserved.available_copper("porter"), 61)
        self.assertEqual(reserved.account("porter").copper, 95)
        self.assertEqual(reserved.reserve(trade), reserved)
        with self.assertRaises(ValueError):
            reserved.reserve(replace(trade, copper_from_first=33))
        with self.assertRaises(ValueError):
            reserved.reserve(replace(trade, trade_id="duplicate"))
        with self.assertRaises(ValueError):
            reserved.reserve(Trade("other", "porter", "shop", copper_from_first=62))
        with self.assertRaises(ValueError):
            reserved.repair("porter", "shield", 1, price_copper=62, payee="shop")

        restored = Inventory.from_json(reserved.to_json())
        self.assertEqual(restored, reserved)
        committed = restored.commit("order")
        self.assertEqual(committed.trade("order").status, TradeStatus.COMMITTED)
        self.assertEqual(committed.commit("order"), committed)
        self.assertEqual(committed.item("sold").owner_id, "porter")
        self.assertEqual(committed.item("sold").quantity, 2)
        self.assertEqual(committed.item("supply").quantity, 4)
        self.assertEqual(committed.account("porter").copper, 61)
        self.assertEqual(committed.account("shop").copper, 59)
        self.assertEqual(committed, Inventory.from_json(committed.to_json()))
        self.assertEqual(
            committed,
            self.state.purchase("order", "porter", "shop", Handoff("supply", 2, "sold"), 17),
        )
        with self.assertRaises(ValueError):
            committed.cancel("order")

    def test_container_trade_locks_contents_and_preserves_hierarchy(self):
        trade = Trade(
            "exchange", "shop", "porter", (Handoff("case", 1),), (Handoff("shield", 1),)
        )
        reserved = self.state.reserve(trade)
        with self.assertRaises(ValueError):
            reserved.place("shop", "map", Placement.CARRIED)
        with self.assertRaises(ValueError):
            reserved.place("shop", "supply", Placement.STOWED, "case")
        with self.assertRaises(ValueError):
            reserved.damage("shield", 10)
        with self.assertRaises(ValueError):
            reserved.reserve(Trade("other", "shop", "porter", (Handoff("map", 1),)))
        committed = reserved.commit("exchange")
        self.assertEqual(committed.item("shield").owner_id, "shop")
        self.assertEqual(committed.item("case").owner_id, "porter")
        self.assertEqual(committed.item("insert").owner_id, "porter")
        self.assertEqual(committed.item("map").owner_id, "porter")
        self.assertEqual(committed.item("map").container_id, "insert")
        self.assertEqual(committed.item("insert").container_id, "case")
        self.assertEqual(committed.accounts, self.state.accounts)

    def test_commit_revalidates_capacity_without_partial_settlement(self):
        state = Inventory(
            (Account("buyer", 30, strength=0), Account("seller")),
            (Item("crate", "seller", "crate", bulk_tenths=60),
             Item("parcel", "seller", "parcel", bulk_tenths=50)),
        )
        reserved = state.reserve(
            Trade("order", "buyer", "seller", from_second=(Handoff("crate", 1),),
                  copper_from_first=20)
        )
        crowded = reserved.transfer("gift", "seller", "buyer", Handoff("parcel", 1))
        self.assertEqual(
            crowded.transfer("gift", "seller", "buyer", Handoff("parcel", 1)), crowded
        )
        with self.assertRaises(ValueError):
            crowded.commit("order")
        self.assertEqual(crowded.trade("order").status, TradeStatus.RESERVED)
        self.assertEqual(crowded.item("crate").owner_id, "seller")
        self.assertEqual(crowded.account("seller").copper, 0)
        cleared = crowded.transfer("return", "buyer", "seller", Handoff("parcel", 1))
        self.assertEqual(cleared.commit("order").item("crate").owner_id, "buyer")

    def test_cancel_releases_holds(self):
        reserved = self.state.reserve(
            Trade("order", "porter", "shop", from_second=(Handoff("supply", 6),), copper_from_first=95)
        )
        cancelled = reserved.cancel("order")
        self.assertEqual(cancelled.cancel("order"), cancelled)
        self.assertEqual(cancelled.available_copper("porter"), 95)
        self.assertEqual(cancelled.items, reserved.items)
        with self.assertRaises(ValueError):
            cancelled.commit("order")
        cancelled.reserve(Trade("replacement", "porter", "shop", from_second=(Handoff("supply", 6),)))

    def test_bulk_and_hand_boundaries(self):
        base = Inventory((Account("porter", strength=0),), (
            Item("cargo", "porter", "cargo", bulk_tenths=59),
        ))
        self.assertEqual(base.bulk("porter"), 5)
        self.assertFalse(base.encumbered("porter"))
        extra = Item("light", "porter", "light", bulk_tenths=1)
        encumbered = replace(base, items=(*base.items, extra))
        self.assertTrue(encumbered.encumbered("porter"))
        limit = replace(base, items=(replace(base.items[0], bulk_tenths=109),))
        self.assertEqual(limit.bulk("porter"), 10)
        with self.assertRaises(ValueError):
            replace(limit, items=(*limit.items, extra))

        held = self.state.place("porter", "pole", Placement.HELD)
        with self.assertRaises(ValueError):
            held.place("porter", "shield", Placement.HELD)
        with self.assertRaises(ValueError):
            self.state.place("porter", "shield", Placement.WORN)
        with self.assertRaises(ValueError):
            self.state.place("shop", "shield", Placement.HELD)

    def test_invalid_containers_and_duplicate_ownership(self):
        with self.assertRaises(ValueError):
            self.state.place("shop", "case", Placement.STOWED, "insert")
        with self.assertRaises(ValueError):
            self.state.place("porter", "shield", Placement.STOWED, "case")
        with self.assertRaises(ValueError):
            self.state.place("shop", "supply", Placement.STOWED, "insert")
        with self.assertRaises(ValueError):
            replace(self.state, items=(*self.state.items, replace(self.state.item("supply"), owner_id="porter")))
        with self.assertRaises(ValueError):
            self.state.reserve(Trade("one", "shop", "porter", (Handoff("supply", 5),)))
        with self.assertRaises(ValueError):
            self.state.reserve(Trade("one", "shop", "porter", (Handoff("supply", 7),)))
        with self.assertRaises(ValueError):
            self.state.reserve(Trade("one", "porter", "shop", (Handoff("supply", 1, "wrong"),)))

    def test_durability_hardness_broken_destroyed_and_paid_repair(self):
        shield = self.state.damage("shield", 5)
        self.assertEqual(shield, self.state)
        shield = shield.damage("shield", 15)
        durability = shield.item("shield").durability
        assert durability is not None
        self.assertEqual(durability.hp, 10)
        self.assertTrue(durability.broken)
        with self.assertRaises(ValueError):
            shield.place("porter", "shield", Placement.HELD)
        repaired = shield.repair("porter", "shield", 100, price_copper=20, payee="shop")
        self.assertEqual(repaired.item("shield"), self.state.item("shield"))
        self.assertEqual(repaired.account("porter").copper, 75)
        self.assertEqual(repaired.account("shop").copper, 45)
        destroyed = shield.damage("shield", 30)
        destroyed_durability = destroyed.item("shield").durability
        assert destroyed_durability is not None
        self.assertTrue(destroyed_durability.destroyed)
        with self.assertRaises(ValueError):
            destroyed.repair("porter", "shield", 1)
        weapon = self.state.damage("pole", 4).item("pole").durability
        assert weapon is not None
        self.assertEqual(weapon.hp, 11)

    def test_invalid_snapshot_rejected(self):
        data = json.loads(self.state.to_json())
        data["accounts"][0]["copper"] = -1
        with self.assertRaises(ValueError):
            Inventory.from_json(json.dumps(data))
        data["version"] = True
        with self.assertRaises(ValueError):
            Inventory.from_json(json.dumps(data))
