"""Supply-constrained travel through the campaign clock."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ttrpg_engine.time import ClockState
from ttrpg_engine.world.geography import Route, TravelInterruption, TravelStep, next_travel_step

from .flows import Rate
from .model import Commodity, EconomyError, Ledger, Stock, identifier, integer


@dataclass(frozen=True, slots=True)
class SuppliedJourney:
    route: Route
    supply_depot_id: str
    rates: tuple[Rate, ...]
    elapsed_seconds: int = 0

    def __post_init__(self) -> None:
        identifier(self.supply_depot_id, "supply depot")
        if not isinstance(self.route, Route):
            raise EconomyError("invalid travel route")
        duration = integer(self.route.seconds, "route duration")
        if integer(self.elapsed_seconds, "journey progress") > duration:
            raise EconomyError("journey progress exceeds route duration")
        if (not isinstance(self.rates, tuple)
                or any(not isinstance(rate, Rate) for rate in self.rates)
                or len({rate.commodity.commodity_id for rate in self.rates}) != len(self.rates)):
            raise EconomyError("invalid or duplicate supply rate")


@dataclass(frozen=True, slots=True)
class SuppliedTravelStep:
    travel: TravelStep
    journey: SuppliedJourney
    ledger: Ledger
    supplies_used: tuple[Stock, ...]
    shortage: tuple[Commodity, ...]


def next_supplied_step(
    journey: SuppliedJourney,
    ledger: Ledger,
    clock: ClockState,
    authorized_until_tick: int,
    interruption: TravelInterruption | None = None,
) -> SuppliedTravelStep:
    """Propose a single atomic clock, journey and stock transition."""
    integer(authorized_until_tick, "authorized travel tick", clock.tick)
    depot = ledger.depot(journey.supply_depot_id)
    elapsed = journey.elapsed_seconds
    limits = tuple(
        (rate.commodity, rate.affordable_until(elapsed, depot.quantity(rate.commodity)))
        for rate in journey.rates
    )
    destination = journey.route.seconds
    limit = min((seconds for _, seconds in limits), default=destination)
    target = min(authorized_until_tick, clock.tick + limit - elapsed)
    step = next_travel_step(clock, journey.route, elapsed, target, interruption)

    consumed = []
    for rate in journey.rates:
        quantity = rate.total_at(step.elapsed_seconds) - rate.total_at(elapsed)
        if quantity:
            consumed.append(Stock(rate.commodity, quantity))
            ledger = ledger._change_stock(journey.supply_depot_id, rate.commodity, -quantity)

    shortage: tuple[Commodity, ...] = ()
    # Give boundary occurrences and explicit authored stops priority over shortage.
    reached_tick = clock.tick + step.elapsed_seconds - elapsed
    occurrence_due = clock.pending and clock.pending[0].next_due.due_at == reached_tick
    if (not occurrence_due and step.interruption is None
            and step.elapsed_seconds == limit < destination):
        shortage = tuple(commodity for commodity, seconds in limits if seconds == limit)
    return SuppliedTravelStep(
        step, replace(journey, elapsed_seconds=step.elapsed_seconds),
        ledger, tuple(consumed), shortage,
    )
