"""Bounded commodities, stockrooms, transfers, and fixed-price trade."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER


class EconomyError(ValueError):
    """An invalid economy transition or quantity."""


def integer(value: object, label: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= MAX_INTEGER:
        raise EconomyError(f"invalid {label}")
    return value


def identifier(value: object, label: str) -> None:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise EconomyError(f"invalid {label}")


@dataclass(frozen=True, slots=True)
class Commodity:
    commodity_id: str
    unit: str

    def __post_init__(self) -> None:
        identifier(self.commodity_id, "commodity ID")
        identifier(self.unit, "unit ID")


@dataclass(frozen=True, slots=True)
class Stock:
    commodity: Commodity
    quantity: int

    def __post_init__(self) -> None:
        if not isinstance(self.commodity, Commodity):
            raise EconomyError("invalid commodity")
        integer(self.quantity, "stock quantity")


@dataclass(frozen=True, slots=True)
class Depot:
    depot_id: str
    copper: int
    stock: tuple[Stock, ...] = ()

    def __post_init__(self) -> None:
        identifier(self.depot_id, "depot ID")
        integer(self.copper, "copper balance")
        if (not isinstance(self.stock, tuple)
                or any(not isinstance(line, Stock) for line in self.stock)
                or len({line.commodity.commodity_id for line in self.stock}) != len(self.stock)):
            raise EconomyError("invalid or duplicate depot stock")

    def quantity(self, commodity: Commodity) -> int:
        if not isinstance(commodity, Commodity):
            raise EconomyError("invalid commodity")
        for line in self.stock:
            if line.commodity.commodity_id == commodity.commodity_id:
                if line.commodity != commodity:
                    raise EconomyError("commodity unit mismatch")
                return line.quantity
        return 0

    def _change_stock(self, commodity: Commodity, delta: int) -> Depot:
        current = self.quantity(commodity)
        if delta == 0:
            return self
        updated = Stock(commodity, current + delta)
        if any(line.commodity == commodity for line in self.stock):
            return replace(self, stock=tuple(updated if line.commodity == commodity else line
                                             for line in self.stock))
        return replace(self, stock=(*self.stock, updated))


@dataclass(frozen=True, slots=True)
class Price:
    commodity: Commodity
    copper_per_unit: int

    def __post_init__(self) -> None:
        if not isinstance(self.commodity, Commodity):
            raise EconomyError("invalid price commodity")
        integer(self.copper_per_unit, "copper per unit")

    def total_copper(self, shipment: Stock) -> int:
        if shipment.commodity != self.commodity:
            raise EconomyError("price and shipment dimensions differ")
        return integer(self.copper_per_unit * shipment.quantity, "total copper")


@dataclass(frozen=True, slots=True)
class Ledger:
    """Immutable wholesale balances. A trusted service persists transitions."""

    depots: tuple[Depot, ...]

    def __post_init__(self) -> None:
        if (not isinstance(self.depots, tuple)
                or any(not isinstance(depot, Depot) for depot in self.depots)
                or len({depot.depot_id for depot in self.depots}) != len(self.depots)):
            raise EconomyError("invalid or duplicate depots")
        commodities: dict[str, Commodity] = {}
        for depot in self.depots:
            for line in depot.stock:
                commodity = line.commodity
                if commodities.setdefault(commodity.commodity_id, commodity) != commodity:
                    raise EconomyError("commodity unit mismatch across depots")

    def depot(self, depot_id: str) -> Depot:
        for depot in self.depots:
            if depot.depot_id == depot_id:
                return depot
        raise EconomyError("unknown depot")

    def transfer(self, source_id: str, destination_id: str, shipment: Stock) -> Ledger:
        return self._exchange(source_id, destination_id, shipment, 0)

    def purchase(self, seller_id: str, buyer_id: str, shipment: Stock, price: Price) -> Ledger:
        return self._exchange(seller_id, buyer_id, shipment, price.total_copper(shipment))

    def _exchange(self, seller_id: str, buyer_id: str, shipment: Stock, copper: int) -> Ledger:
        if seller_id == buyer_id or shipment.quantity == 0:
            raise EconomyError("exchange requires distinct depots and positive quantity")
        seller = self.depot(seller_id)
        buyer = self.depot(buyer_id)
        if seller.quantity(shipment.commodity) < shipment.quantity or buyer.copper < copper:
            raise EconomyError("insufficient stock or copper")
        seller = replace(seller._change_stock(shipment.commodity, -shipment.quantity),
                         copper=seller.copper + copper)
        buyer = replace(buyer._change_stock(shipment.commodity, shipment.quantity),
                        copper=buyer.copper - copper)
        updates = {seller_id: seller, buyer_id: buyer}
        return Ledger(tuple(updates.get(depot.depot_id, depot) for depot in self.depots))

    def _change_stock(self, depot_id: str, commodity: Commodity, delta: int) -> Ledger:
        depot = self.depot(depot_id)._change_stock(commodity, delta)
        return Ledger(tuple(depot if current.depot_id == depot_id else current
                            for current in self.depots))
