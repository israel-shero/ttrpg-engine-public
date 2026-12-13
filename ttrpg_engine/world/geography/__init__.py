"""Deterministic regional routes and travel limits for the campaign clock."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from heapq import heappop, heappush

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER
from ttrpg_engine.time import ClockState, ClockStep, next_advance


class TravelError(ValueError):
    """Invalid geography, unavailable route, or invalid travel progress."""


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise TravelError("invalid geography identifier")


def _integer(value: int, minimum: int = 0, maximum: int = MAX_INTEGER) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise TravelError("geography quantity outside allowed range")


class Certainty(StrEnum):
    CANON = "canon"
    ESTIMATE = "estimate"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Provenance:
    source: str
    certainty: Certainty

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise TravelError("provenance requires a source")
        if not isinstance(self.certainty, Certainty):
            raise TravelError("invalid provenance certainty")


@dataclass(frozen=True, slots=True)
class Settlement:
    id: str
    provenance: Provenance
    water_access: bool = False

    def __post_init__(self) -> None:
        _identifier(self.id)
        if not isinstance(self.provenance, Provenance):
            raise TravelError("settlement requires provenance")
        if type(self.water_access) is not bool:
            raise TravelError("invalid water access flag")


class LinkKind(StrEnum):
    ROAD = "road"
    WATERWAY = "waterway"


class Terrain(StrEnum):
    PLAIN = "plain"
    FOREST = "forest"
    MOUNTAIN = "mountain"
    WATER = "water"


class MovementMode(StrEnum):
    FOOT = "foot"
    MOUNTED = "mounted"
    BOAT = "boat"


LAND_MODES = frozenset({MovementMode.FOOT, MovementMode.MOUNTED})


@dataclass(frozen=True, slots=True)
class Link:
    """A directed connection. Cost is in the network's base currency units."""

    id: str
    origin: str
    destination: str
    kind: LinkKind
    terrain: Terrain
    distance_m: int
    cost: int
    modes: frozenset[MovementMode]
    provenance: Provenance

    def __post_init__(self) -> None:
        for identifier in (self.id, self.origin, self.destination):
            _identifier(identifier)
        _integer(self.distance_m, 1)
        _integer(self.cost)
        if not isinstance(self.provenance, Provenance):
            raise TravelError("link requires provenance")
        if self.origin == self.destination:
            raise TravelError("link endpoints must differ")
        if not isinstance(self.kind, LinkKind) or not isinstance(self.terrain, Terrain):
            raise TravelError("invalid link kind or terrain")
        if not isinstance(self.modes, frozenset) or not self.modes or any(
            not isinstance(mode, MovementMode) for mode in self.modes
        ):
            raise TravelError("link requires immutable, typed movement modes")
        if self.kind is LinkKind.WATERWAY:
            if self.terrain is not Terrain.WATER or self.modes != {MovementMode.BOAT}:
                raise TravelError("waterways require water terrain and boat travel")
        elif self.terrain is Terrain.WATER or not self.modes <= LAND_MODES:
            raise TravelError("roads require land terrain and land travel")


@dataclass(frozen=True, slots=True)
class TravelProfile:
    mode: MovementMode
    base_speed_m_per_hour: int

    def __post_init__(self) -> None:
        if not isinstance(self.mode, MovementMode):
            raise TravelError("invalid movement mode")
        _integer(self.base_speed_m_per_hour, 1)


class RouteMetric(StrEnum):
    TIME = "time"
    DISTANCE = "distance"
    COST = "cost"


@dataclass(frozen=True, slots=True)
class RouteLeg:
    link: Link
    seconds: int


@dataclass(frozen=True, slots=True)
class Route:
    origin: Settlement
    destination: Settlement
    legs: tuple[RouteLeg, ...]

    @property
    def seconds(self) -> int:
        return sum(leg.seconds for leg in self.legs)

    @property
    def distance_m(self) -> int:
        return sum(leg.link.distance_m for leg in self.legs)

    @property
    def cost(self) -> int:
        return sum(leg.link.cost for leg in self.legs)


_TERRAIN_SPEED_PERCENT = {
    Terrain.PLAIN: 100,
    Terrain.FOREST: 80,
    Terrain.MOUNTAIN: 50,
    Terrain.WATER: 100,
}

_RouteScore = tuple[int, int, int, int, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class TravelNetwork:
    settlements: tuple[Settlement, ...]
    links: tuple[Link, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.settlements, tuple) or not isinstance(self.links, tuple):
            raise TravelError("network requires immutable settlements and links")
        settlements = {settlement.id: settlement for settlement in self.settlements}
        if len(settlements) != len(self.settlements):
            raise TravelError("duplicate settlement ID")
        if len({link.id for link in self.links}) != len(self.links):
            raise TravelError("duplicate link ID")
        for link in self.links:
            if link.origin not in settlements or link.destination not in settlements:
                raise TravelError("unknown link endpoint")
            if link.kind is LinkKind.WATERWAY and not (
                settlements[link.origin].water_access and settlements[link.destination].water_access
            ):
                raise TravelError("waterway endpoints require water access")

    def shortest_route(
        self,
        origin: str,
        destination: str,
        profile: TravelProfile,
        *,
        metric: RouteMetric = RouteMetric.TIME,
        weather_speed_percent: Mapping[Terrain, int] | None = None,
    ) -> Route:
        """Find a single-mode route. Weather speed zero closes affected links."""
        settlements = {settlement.id: settlement for settlement in self.settlements}
        if origin not in settlements or destination not in settlements:
            raise TravelError("unknown route endpoint")
        if not isinstance(metric, RouteMetric):
            raise TravelError("invalid route metric")
        metric_index = (RouteMetric.TIME, RouteMetric.DISTANCE, RouteMetric.COST).index(metric)
        weather = dict(weather_speed_percent or {})
        for terrain, percent in weather.items():
            if not isinstance(terrain, Terrain):
                raise TravelError("unknown weather terrain")
            _integer(percent)
        outgoing: dict[str, list[RouteLeg]] = {}
        for link in self.links:
            weather_percent = weather.get(link.terrain, 100)
            if profile.mode not in link.modes or weather_percent == 0:
                continue
            numerator = link.distance_m * 3600 * 100 * 100
            denominator = (
                profile.base_speed_m_per_hour * _TERRAIN_SPEED_PERCENT[link.terrain]
                * weather_percent
            )
            seconds = (numerator + denominator - 1) // denominator
            outgoing.setdefault(link.origin, []).append(RouteLeg(link, seconds))

        initial: _RouteScore = (0, 0, 0, 0, ())
        best = {origin: initial}
        pending: list[tuple[_RouteScore, str, tuple[RouteLeg, ...]]] = [(initial, origin, ())]
        while pending:
            score, current, legs = heappop(pending)
            if score != best[current]:
                continue
            if current == destination:
                return Route(settlements[origin], settlements[destination], legs)
            _, elapsed, distance, cost, link_ids = score
            for leg in outgoing.get(current, ()):
                target = leg.link.destination
                totals = (elapsed + leg.seconds, distance + leg.link.distance_m, cost + leg.link.cost)
                next_score: _RouteScore = (
                    totals[metric_index],
                    *totals,
                    (*link_ids, leg.link.id),
                )
                if target not in best or next_score < best[target]:
                    best[target] = next_score
                    heappush(pending, (next_score, target, (*legs, leg)))
        raise TravelError("no eligible route")


@dataclass(frozen=True, slots=True)
class TravelInterruption:
    id: str
    elapsed_seconds: int

    def __post_init__(self) -> None:
        _identifier(self.id)
        _integer(self.elapsed_seconds)


@dataclass(frozen=True, slots=True)
class TravelStep:
    """Proposed clock step and journey progress after it commits."""

    clock_step: ClockStep | None
    elapsed_seconds: int
    interruption: TravelInterruption | None


def next_travel_step(
    clock: ClockState,
    route: Route,
    elapsed_seconds: int,
    authorized_until_tick: int,
    interruption: TravelInterruption | None = None,
) -> TravelStep:
    """Plan toward the earliest of the authorized tick, arrival, and a travel stop.

    The trusted caller commits the clock step and journey progress together.
    The caller removes a handled interruption before resuming.
    """
    duration = route.seconds
    _integer(elapsed_seconds, 0, duration)
    _integer(authorized_until_tick, clock.tick)
    stop_at = duration
    if interruption is not None:
        _integer(interruption.elapsed_seconds, elapsed_seconds, duration)
        stop_at = interruption.elapsed_seconds
    target = min(authorized_until_tick, clock.tick + stop_at - elapsed_seconds)
    step = next_advance(clock, target)
    reached_tick = clock.tick if step is None else step.in_world_time
    elapsed = elapsed_seconds + reached_tick - clock.tick
    occurrence_due = clock.pending and clock.pending[0].next_due.due_at == reached_tick
    interruption_reached = (
        interruption is not None and elapsed == stop_at and not occurrence_due
    )
    return TravelStep(step, elapsed, interruption if interruption_reached else None)
