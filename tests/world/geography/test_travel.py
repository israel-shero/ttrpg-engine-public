from dataclasses import replace
from unittest import TestCase

from ttrpg_engine.contracts import MAX_INTEGER
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.time import ClockError, ClockState, Occurrence, Schedule, apply_clock_event
from ttrpg_engine.world.geography import (
    Certainty,
    Link,
    LinkKind,
    MovementMode,
    Provenance,
    RouteMetric,
    Settlement,
    Terrain,
    TravelError,
    TravelInterruption,
    TravelNetwork,
    TravelProfile,
    next_travel_step,
)

CANON = Provenance("Synthetic regional plan", Certainty.CANON)
ESTIMATE = Provenance("Synthetic field survey", Certainty.ESTIMATE)
WALK = TravelProfile(MovementMode.FOOT, 3600)
BOAT = TravelProfile(MovementMode.BOAT, 3600)
A = Settlement("a", CANON, water_access=True)
B = Settlement("b", CANON)
C = Settlement("c", CANON, water_access=True)


def road(
    id: str, origin: Settlement, destination: Settlement, distance: int,
    *, terrain: Terrain = Terrain.PLAIN, cost: int = 0,
) -> Link:
    return Link(
        id, origin.id, destination.id, LinkKind.ROAD, terrain, distance, cost,
        frozenset({MovementMode.FOOT}), ESTIMATE,
    )


class GeographyTests(TestCase):
    def test_route_metric_and_provenance(self) -> None:
        direct = road("mountain-pass", A, C, 2000, terrain=Terrain.MOUNTAIN)
        first = road("first-road", A, B, 1500, cost=3)
        second = road("second-road", B, C, 1500, cost=5)
        network = TravelNetwork((A, B, C), (direct, first, second))

        fastest = network.shortest_route("a", "c", WALK)
        self.assertEqual(tuple(leg.link for leg in fastest.legs), (first, second))
        self.assertEqual((fastest.seconds, fastest.distance_m, fastest.cost), (3000, 3000, 8))
        self.assertEqual((fastest.origin.provenance, fastest.legs[0].link.provenance), (CANON, ESTIMATE))
        for metric in (RouteMetric.DISTANCE, RouteMetric.COST):
            route = network.shortest_route("a", "c", WALK, metric=metric)
            self.assertEqual((route.seconds, route.distance_m, route.cost), (4000, 2000, 0))
        self.assertEqual(network.shortest_route("a", "a", WALK).seconds, 0)

    def test_weather_and_ties(self) -> None:
        named_first = road("forest-a", A, C, 1, terrain=Terrain.FOREST)
        named_second = replace(named_first, id="forest-z")
        plain = road("plain", A, C, 4)
        for links in ((named_first, named_second, plain), (plain, named_second, named_first)):
            network = TravelNetwork((A, C), links)
            favored = network.shortest_route("a", "c", WALK)
            self.assertEqual((favored.legs[0].link, favored.seconds), (named_first, 2))
            slowed = network.shortest_route("a", "c", WALK, weather_speed_percent={Terrain.FOREST: 50})
            self.assertEqual((slowed.legs[0].link, slowed.seconds), (named_first, 3))
            for speed in (0, 25):
                rerouted = network.shortest_route(
                    "a", "c", WALK, weather_speed_percent={Terrain.FOREST: speed},
                )
                self.assertEqual(rerouted.legs[0].link, plain)
            with self.assertRaises(TravelError):
                network.shortest_route("a", "c", WALK, weather_speed_percent={Terrain.FOREST: -5})

    def test_direction_mode_and_water_access(self) -> None:
        water = Link(
            "channel", "a", "c", LinkKind.WATERWAY, Terrain.WATER, 2, 9,
            frozenset({MovementMode.BOAT}), ESTIMATE,
        )
        path = road("road", A, C, 3)
        network = TravelNetwork((A, C), (water, path))
        self.assertEqual(network.shortest_route("a", "c", BOAT).legs[0].link, water)
        self.assertEqual(network.shortest_route("a", "c", WALK).legs[0].link, path)
        with self.assertRaises(TravelError):
            network.shortest_route("c", "a", WALK)
        with self.assertRaises(TravelError):
            network.shortest_route("a", "c", TravelProfile(MovementMode.MOUNTED, 1))
        with self.assertRaises(TravelError):
            TravelNetwork((A, B), (replace(water, destination="b"),))
        with self.assertRaises(TravelError):
            replace(water, modes=frozenset({MovementMode.FOOT}))
        with self.assertRaises(TravelError):
            replace(path, terrain=Terrain.WATER)

    def test_invalid_network_quantities_and_references(self) -> None:
        path = road("road", A, C, 3)
        for settlements, links in (
            ((A,), (path,)), ((A, A, C), (path,)), ((A, C), (path, path)),
        ):
            with self.assertRaises(TravelError):
                TravelNetwork(settlements, links)
        with self.assertRaises(TravelError):
            TravelNetwork((A,), ()).shortest_route("a", "missing", WALK)
        with self.assertRaises(TravelError):
            replace(path, distance_m=0)
        with self.assertRaises(TravelError):
            replace(path, cost=-1)
        with self.assertRaises(TravelError):
            replace(path, destination=path.origin)
        with self.assertRaises(TravelError):
            replace(CANON, source="  ")
        with self.assertRaises(TravelError):
            TravelProfile(MovementMode.FOOT, False)


class TravelClockTests(TestCase):
    def setUp(self) -> None:
        self.route = TravelNetwork(
            (A, C), (road("trail", A, C, 20),),
        ).shortest_route("a", "c", WALK)

    def test_interruption_caps_authorized_elapsed_and_resumed_arrival(self) -> None:
        weather_stop = TravelInterruption("washout", 5)
        clock = ClockState(tick=100)
        first = next_travel_step(clock, self.route, 0, 103, weather_stop)
        self.assertEqual((first.elapsed_seconds, first.interruption), (3, None))
        assert first.clock_step is not None
        self.assertEqual(first.clock_step.in_world_time, 103)
        clock = replace(clock, tick=first.clock_step.in_world_time)
        stop = next_travel_step(clock, self.route, first.elapsed_seconds, 200, weather_stop)
        self.assertEqual((stop.elapsed_seconds, stop.interruption), (5, weather_stop))
        assert stop.clock_step is not None
        self.assertEqual(stop.clock_step.in_world_time, 105)
        clock = replace(clock, tick=stop.clock_step.in_world_time)
        unchanged = next_travel_step(clock, self.route, 5, 105, weather_stop)
        self.assertEqual((unchanged.clock_step, unchanged.elapsed_seconds), (None, 5))
        resumed = next_travel_step(clock, self.route, 5, 200)
        self.assertEqual(resumed.elapsed_seconds, 20)
        assert resumed.clock_step is not None
        self.assertEqual(resumed.clock_step.in_world_time, 120)

    def test_scheduled_occurrence_runs_at_travel_stop_before_progress_resumes(self) -> None:
        weather_stop = TravelInterruption("washout", 5)
        due = Occurrence(105, "deadline")
        clock = ClockState(tick=100, pending=(Schedule(due, None, True),))
        elapsed = 0
        for sequence, kind in enumerate(("clock.advanced", "clock.occurrence_due"), start=1):
            proposed = next_travel_step(clock, self.route, elapsed, 200, weather_stop)
            self.assertIsNone(proposed.interruption)
            self.assertEqual(proposed.elapsed_seconds, 5)
            step = proposed.clock_step
            assert step is not None
            self.assertEqual((step.event_type, step.in_world_time), (kind, 105))
            clock = apply_clock_event(clock, EventEnvelope(
                schema_version=1, event_id=f"event-{sequence}", campaign_id="synthetic",
                sequence=sequence, causation_id=None, actor_id="gm", rules_version="calendar-v1",
                in_world_time=step.in_world_time, visibility="secret", receipt_id=None,
                event_type=step.event_type, payload=dict(step.payload), rules_source="Synthetic",
            ))
            elapsed = proposed.elapsed_seconds
        self.assertEqual(clock.interrupt, due)
        with self.assertRaises(ClockError):
            next_travel_step(clock, self.route, elapsed, 200, weather_stop)
        acknowledged = next_travel_step(
            replace(clock, interrupt=None), self.route, elapsed, 105, weather_stop,
        )
        self.assertEqual((acknowledged.clock_step, acknowledged.interruption), (None, weather_stop))

    def test_invalid_and_boundary_progress(self) -> None:
        limit = ClockState(tick=MAX_INTEGER)
        self.assertIsNone(next_travel_step(limit, self.route, 0, MAX_INTEGER).clock_step)
        with self.assertRaises(TravelError):
            next_travel_step(limit, self.route, 21, MAX_INTEGER)
        with self.assertRaises(TravelError):
            next_travel_step(limit, self.route, 0, MAX_INTEGER - 1)
        with self.assertRaises(TravelError):
            next_travel_step(limit, self.route, 4, MAX_INTEGER, TravelInterruption("past", 3))
