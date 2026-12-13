"""Deterministic flow rates and explicitly recorded stochastic adjustments."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum

from ttrpg_engine.contracts import MAX_INTEGER
from ttrpg_engine.time import ClockState

from .model import Commodity, EconomyError, Ledger, Stock, identifier, integer


class FlowDirection(StrEnum):
    PRODUCTION = "production"
    CONSUMPTION = "consumption"


@dataclass(frozen=True, slots=True)
class Rate:
    """Units of one commodity per positive integer world seconds."""

    commodity: Commodity
    units: int
    period_seconds: int

    def __post_init__(self) -> None:
        if not isinstance(self.commodity, Commodity):
            raise EconomyError("invalid rate commodity")
        integer(self.units, "rate numerator", 1)
        integer(self.period_seconds, "rate period in seconds", 1)

    def total_at(self, elapsed_seconds: int) -> int:
        integer(elapsed_seconds, "elapsed seconds")
        return self.units * elapsed_seconds // self.period_seconds

    def affordable_until(self, elapsed_seconds: int, available_units: int) -> int:
        integer(available_units, "available units")
        next_unaffordable = self.total_at(elapsed_seconds) + available_units + 1
        return (next_unaffordable * self.period_seconds - 1) // self.units


@dataclass(frozen=True, slots=True)
class StockFlow:
    """One independently configured flow and its resumable accrual cursor."""

    depot_id: str
    direction: FlowDirection
    rate: Rate
    cursor_tick: int
    remainder: int = 0
    production_cap: int = MAX_INTEGER

    def __post_init__(self) -> None:
        identifier(self.depot_id, "flow depot")
        if not isinstance(self.rate, Rate) or not isinstance(self.direction, FlowDirection):
            raise EconomyError("invalid flow configuration")
        integer(self.cursor_tick, "flow cursor")
        integer(self.remainder, "flow remainder")
        integer(self.production_cap, "production cap")
        if self.remainder >= self.rate.period_seconds:
            raise EconomyError("flow remainder out of range")

    def advance(self, ledger: Ledger, clock: ClockState) -> FlowOutcome:
        """Advance through a committed world tick with exact fractional carry."""
        tick = integer(clock.tick, "clock tick", self.cursor_tick)
        available = ledger.depot(self.depot_id).quantity(self.rate.commodity)
        requested, remainder = divmod(
            self.remainder + (tick - self.cursor_tick) * self.rate.units, self.rate.period_seconds,
        )
        integer(requested, "flow request")
        if self.direction is FlowDirection.PRODUCTION:
            applied = min(requested, max(0, self.production_cap - available))
            delta = applied
        else:
            applied = min(requested, available)
            delta = -applied
        return FlowOutcome(
            replace(self, cursor_tick=tick, remainder=remainder),
            ledger._change_stock(self.depot_id, self.rate.commodity, delta),
            requested, applied,
        )


@dataclass(frozen=True, slots=True)
class FlowOutcome:
    flow: StockFlow
    ledger: Ledger
    requested: int
    applied: int

    @property
    def unapplied(self) -> int:
        """Unmet demand or production blocked by the stock cap."""
        return self.requested - self.applied


@dataclass(frozen=True, slots=True)
class StockShock:
    """Recorded stock gain or loss with a trusted stochastic receipt reference."""

    depot_id: str
    direction: FlowDirection
    amount: Stock
    receipt_id: str

    def __post_init__(self) -> None:
        identifier(self.depot_id, "shock depot")
        identifier(self.receipt_id, "shock receipt")
        if (not isinstance(self.direction, FlowDirection) or not isinstance(self.amount, Stock)
                or self.amount.quantity == 0):
            raise EconomyError("invalid stock shock")

    def apply(self, ledger: Ledger) -> Ledger:
        """Reduce one authorized outcome. Its receipt is verified by the caller."""
        delta = self.amount.quantity
        if self.direction is FlowDirection.CONSUMPTION:
            delta = -delta
        return ledger._change_stock(self.depot_id, self.amount.commodity, delta)
