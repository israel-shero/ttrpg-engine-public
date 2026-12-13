from dataclasses import replace
from unittest import TestCase

from ttrpg_engine.contracts import MAX_INTEGER
from ttrpg_engine.time import ClockError, ClockState, Occurrence, Schedule
from ttrpg_engine.world.economy import (
    Commodity,
    Depot,
    EconomyError,
    FlowDirection,
    Ledger,
    Price,
    Rate,
    Stock,
    StockFlow,
    StockShock,
    SuppliedJourney,
    next_supplied_step,
)
from ttrpg_engine.world.geography import (
    Certainty,
    Link,
    LinkKind,
    MovementMode,
    Provenance,
    Settlement,
    Terrain,
    TravelInterruption,
    TravelNetwork,
    TravelProfile,
)

GRAIN = Commodity("test-grain", "sack")
WATER = Commodity("test-water", "liter")
SUPPLIES = Ledger((
    Depot("test-market", 5, (Stock(GRAIN, 100), Stock(WATER, 100))),
    Depot("test-caravan", 20, (Stock(GRAIN, 2), Stock(WATER, 3))),
))
PRODUCTION = FlowDirection.PRODUCTION
CONSUMPTION = FlowDirection.CONSUMPTION


class LedgerTests(TestCase):
    def test_trade_transfers_same_good_and_copper(self):
        price = Price(GRAIN, 3)
        shipment = Stock(GRAIN, 5)
        traded = SUPPLIES.purchase("test-market", "test-caravan", shipment, price)
        market, caravan = traded.depots
        self.assertEqual((market.quantity(GRAIN), caravan.quantity(GRAIN)), (95, 7))
        self.assertEqual((market.quantity(WATER), caravan.quantity(WATER)), (100, 3))
        self.assertEqual((market.copper, caravan.copper), (20, 5))
        self.assertEqual(traded.transfer("test-caravan", "test-market", shipment).depots,
                         (replace(SUPPLIES.depots[0], copper=20),
                          replace(SUPPLIES.depots[1], copper=5)))
        self.assertEqual(SUPPLIES.depots[0].copper, 5)

    def test_empty_stock_acquired_and_invalid_transfers_rejected(self):
        new_depot = Depot("test-cache", 0)
        ledger = Ledger((*SUPPLIES.depots, new_depot))
        loaded = ledger.transfer("test-market", "test-cache", Stock(WATER, 5))
        self.assertEqual(loaded.depot("test-cache").quantity(WATER), 5)
        for source, destination, amount in (
            ("test-market", "test-market", 1),
            ("test-market", "test-cache", 0),
            ("test-cache", "test-market", 1),
            ("test-market", "unknown", 1),
        ):
            with self.subTest(source=source, destination=destination, amount=amount):
                with self.assertRaises(EconomyError):
                    ledger.transfer(source, destination, Stock(WATER, amount))
        with self.assertRaises(EconomyError):
            SUPPLIES.purchase("test-market", "test-caravan", Stock(GRAIN, 21), Price(GRAIN, 1))
        with self.assertRaises(EconomyError):
            Price(GRAIN, MAX_INTEGER).total_copper(Stock(GRAIN, 2))

    def test_dimension_mismatches_and_unsafe_fields_rejected(self):
        grain_kg = Commodity(GRAIN.commodity_id, "kilogram")
        with self.assertRaisesRegex(EconomyError, "dimension"):
            Price(grain_kg, 1).total_copper(Stock(GRAIN, 1))
        with self.assertRaisesRegex(EconomyError, "unit"):
            SUPPLIES.transfer("test-market", "test-caravan", Stock(grain_kg, 1))
        with self.assertRaisesRegex(EconomyError, "unit"):
            Ledger((*SUPPLIES.depots, Depot("test-cache", 0, (Stock(grain_kg, 1),))))
        with self.assertRaises(EconomyError):
            Depot("test-cache", 0, (Stock(GRAIN, 1), Stock(GRAIN, 1)))
        with self.assertRaises(EconomyError):
            Stock(GRAIN, False)
        with self.assertRaises(EconomyError):
            Price(GRAIN, -1)


class FlowTests(TestCase):
    def test_fractional_carry_is_independent_of_tick_partition(self):
        flow = StockFlow("test-market", PRODUCTION, Rate(GRAIN, 5, 7), 40)
        whole = flow.advance(SUPPLIES, ClockState(tick=109))
        first = flow.advance(SUPPLIES, ClockState(tick=41))
        second = first.flow.advance(first.ledger, ClockState(tick=105))
        third = second.flow.advance(second.ledger, ClockState(tick=109))
        self.assertEqual((whole.ledger, whole.flow), (third.ledger, third.flow))
        self.assertEqual(whole.requested, first.requested + second.requested + third.requested)
        self.assertEqual((whole.requested, whole.applied, whole.unapplied), (49, 49, 0))
        same = whole.flow.advance(whole.ledger, ClockState(tick=109))
        self.assertEqual((same.ledger, same.requested), (whole.ledger, 0))
        with self.assertRaises(EconomyError):
            whole.flow.advance(whole.ledger, ClockState(tick=108))

    def test_production_cap_and_unmet_demand(self):
        harvest = StockFlow("test-market", PRODUCTION, Rate(GRAIN, 12, 10), 0, production_cap=103)
        out = harvest.advance(SUPPLIES, ClockState(tick=10))
        self.assertEqual((out.applied, out.unapplied), (3, 9))
        self.assertEqual(out.ledger.depot("test-market").quantity(GRAIN), 103)
        demand = StockFlow("test-caravan", CONSUMPTION, Rate(GRAIN, 12, 10), 0)
        out = demand.advance(out.ledger, ClockState(tick=10))
        self.assertEqual((out.applied, out.unapplied), (2, 10))
        self.assertEqual(out.ledger.depot("test-caravan").quantity(GRAIN), 0)
        self.assertEqual(tuple(depot.copper for depot in out.ledger.depots), (5, 20))
        with self.assertRaises(EconomyError):
            Rate(WATER, 1, 0)
        with self.assertRaises(EconomyError):
            replace(demand, remainder=10)

    def test_shock_requires_record_and_never_resolves_randomness(self):
        spoilage = StockShock("test-caravan", CONSUMPTION, Stock(WATER, 2), "test-roll-receipt")
        self.assertEqual(spoilage.apply(SUPPLIES).depot("test-caravan").quantity(WATER), 1)
        found = replace(spoilage, direction=PRODUCTION)
        self.assertEqual(found.apply(SUPPLIES).depot("test-caravan").quantity(WATER), 5)
        with self.assertRaises(EconomyError):
            replace(spoilage, receipt_id="")
        with self.assertRaises(EconomyError):
            replace(spoilage, amount=Stock(WATER, 4)).apply(SUPPLIES)


class SupplyTravelTests(TestCase):
    def setUp(self):
        canon = Provenance("Synthetic supply routes", Certainty.CANON)
        points = (Settlement("test-from", canon), Settlement("test-to", canon))
        modes = frozenset({MovementMode.FOOT})
        link = Link("test-path", "test-from", "test-to", LinkKind.ROAD, Terrain.PLAIN,
                    20, 0, modes, canon)
        profile = TravelProfile(MovementMode.FOOT, 3600)
        route = TravelNetwork(points, (link,)).shortest_route("test-from", "test-to", profile)
        self.journey = SuppliedJourney(route, "test-caravan", (Rate(WATER, 2, 5),))
        self.clock = ClockState(tick=10)

    def test_supply_horizon_and_resupply_preserve_fractional_progress(self):
        reached = next_supplied_step(self.journey, SUPPLIES, self.clock, 30)
        self.assertEqual(reached.travel.clock_step.in_world_time, 19)
        self.assertEqual(reached.journey.elapsed_seconds, 9)
        self.assertEqual(reached.supplies_used, (Stock(WATER, 3),))
        self.assertEqual(reached.shortage, (WATER,))
        stopped_clock = replace(self.clock, tick=19)
        blocked = next_supplied_step(reached.journey, reached.ledger, stopped_clock, 30)
        self.assertIsNone(blocked.travel.clock_step)
        self.assertEqual(blocked.supplies_used, ())
        self.assertEqual(blocked.shortage, (WATER,))
        resupplied = reached.ledger.transfer("test-market", "test-caravan", Stock(WATER, 5))
        arrived = next_supplied_step(reached.journey, resupplied, stopped_clock, 30)
        self.assertEqual(arrived.journey.elapsed_seconds, 20)
        self.assertEqual(arrived.supplies_used, (Stock(WATER, 5),))
        self.assertEqual(arrived.shortage, ())
        self.assertEqual(arrived.ledger.depot("test-caravan").quantity(WATER), 0)

    def test_authored_interruption_and_schedule_have_priority_at_supply_stop(self):
        weather = TravelInterruption("test-washout", 9)
        phase_one = next_supplied_step(self.journey, SUPPLIES, self.clock, 12, weather)
        self.assertEqual(phase_one.journey.elapsed_seconds, 2)
        self.assertIsNone(phase_one.travel.interruption)
        self.assertEqual(phase_one.supplies_used, ())
        phase_two = next_supplied_step(phase_one.journey, phase_one.ledger,
                                       replace(self.clock, tick=12), 30, weather)
        self.assertEqual(phase_two.travel.interruption, weather)
        self.assertEqual(phase_two.supplies_used, (Stock(WATER, 3),))
        self.assertEqual(phase_two.shortage, ())
        occurrence = Occurrence(19, "test-schedule")
        pending = replace(self.clock, pending=(Schedule(occurrence, None, False),))
        queued = next_supplied_step(self.journey, SUPPLIES, pending, 30, weather)
        self.assertIsNone(queued.travel.interruption)
        self.assertEqual(queued.shortage, ())
        self.assertEqual(queued.journey.elapsed_seconds, 9)
        with self.assertRaises(ClockError):
            next_supplied_step(self.journey, SUPPLIES, replace(self.clock, interrupt=occurrence), 30)

    def test_multiple_supplies_and_input_bounds(self):
        rate = Rate(GRAIN, 3, 1)
        journey = replace(self.journey, rates=(rate, *self.journey.rates))
        result = next_supplied_step(journey, SUPPLIES, self.clock, 30)
        self.assertEqual(result.journey.elapsed_seconds, 0)
        self.assertEqual(result.shortage, (GRAIN,))
        self.assertIsNone(result.travel.clock_step)
        with self.assertRaises(EconomyError):
            replace(journey, rates=(rate, rate))
        with self.assertRaises(EconomyError):
            replace(journey, elapsed_seconds=21)
        with self.assertRaises(EconomyError):
            next_supplied_step(journey, SUPPLIES, self.clock, 9)
