"""Immutable inventory transitions for a caller-owned campaign revision.

Bulk and object durability follow PF2e Remaster Player Core (first printing,
Fall 2024 errata), pp. 269–273. See https://paizo.com/pathfinder/faq for
the broken-threshold clarification.
Nonphysical accounts represent places such as shops or caches. Copper balances
represent value, so coin Bulk must be represented by separate inventory entries
when denomination counts matter.
"""

import json
from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from ttrpg_engine.rulesets.catalog.pf2e import PF2E_REMASTER_CATALOG

PLAYER_CORE = PF2E_REMASTER_CATALOG.get(
    "pf2e-remaster", "player-core", "first-printing-fall-2024-errata"
)


class Placement(StrEnum):
    CARRIED = "carried"
    WORN = "worn"
    HELD = "held"
    STOWED = "stowed"


class TradeStatus(StrEnum):
    RESERVED = "reserved"
    COMMITTED = "committed"
    CANCELLED = "cancelled"


def _id(value: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("invalid identifier")


def _integer(value: int, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError("invalid integer")


@dataclass(frozen=True, slots=True)
class Account:
    owner_id: str
    copper: int = 0
    strength: int | None = None
    hands: int = 2

    def __post_init__(self) -> None:
        _id(self.owner_id)
        _integer(self.copper)
        _integer(self.hands)
        if self.strength is not None:
            _integer(self.strength, -5)


@dataclass(frozen=True, slots=True)
class Durability:
    hardness: int
    maximum_hp: int
    broken_threshold: int
    hp: int

    def __post_init__(self) -> None:
        _integer(self.hardness)
        _integer(self.maximum_hp, 1)
        _integer(self.broken_threshold)
        _integer(self.hp)
        if self.broken_threshold >= self.maximum_hp or self.hp > self.maximum_hp:
            raise ValueError("invalid durability limits")

    @property
    def destroyed(self) -> bool:
        return self.hp == 0

    @property
    def broken(self) -> bool:
        return 0 < self.hp <= self.broken_threshold

    def damage(self, amount: int) -> "Durability":
        _integer(amount)
        return replace(self, hp=max(0, self.hp - max(0, amount - self.hardness)))

    def repair(self, amount: int) -> "Durability":
        _integer(amount, 1)
        if self.destroyed:
            raise ValueError("destroyed item cannot be repaired")
        return replace(self, hp=min(self.maximum_hp, self.hp + amount))


@dataclass(frozen=True, slots=True)
class Item:
    item_id: str
    owner_id: str
    kind_id: str
    quantity: int = 1
    bulk_tenths: int = 0
    placement: Placement = Placement.CARRIED
    hold_hands: int = 1
    wearable: bool = False
    container_id: str | None = None
    capacity_tenths: int | None = None
    durability: Durability | None = None

    def __post_init__(self) -> None:
        for identifier in (self.item_id, self.owner_id, self.kind_id):
            _id(identifier)
        _integer(self.quantity, 1)
        _integer(self.bulk_tenths)
        _integer(self.hold_hands, 1)
        if not isinstance(self.placement, Placement) or type(self.wearable) is not bool:
            raise ValueError("invalid item placement data")
        if self.container_id is not None:
            _id(self.container_id)
        if (self.placement is Placement.STOWED) != (self.container_id is not None):
            raise ValueError("stowed placement requires a container")
        if self.placement is Placement.WORN and not self.wearable:
            raise ValueError("item cannot be worn")
        if self.capacity_tenths is not None:
            _integer(self.capacity_tenths)
        if self.durability is not None and not isinstance(self.durability, Durability):
            raise ValueError("invalid durability")
        if self.quantity > 1 and (
            self.capacity_tenths is not None
            or self.durability is not None
            or self.placement in (Placement.HELD, Placement.WORN)
        ):
            raise ValueError("stack cannot be equipped or contain individually tracked items")


@dataclass(frozen=True, slots=True)
class Handoff:
    item_id: str
    quantity: int
    split_id: str | None = None

    def __post_init__(self) -> None:
        _id(self.item_id)
        _integer(self.quantity, 1)
        if self.split_id is not None:
            _id(self.split_id)


@dataclass(frozen=True, slots=True)
class Trade:
    trade_id: str
    first: str
    second: str
    from_first: tuple[Handoff, ...] = ()
    from_second: tuple[Handoff, ...] = ()
    copper_from_first: int = 0
    status: TradeStatus = TradeStatus.RESERVED

    def __post_init__(self) -> None:
        for identifier in (self.trade_id, self.first, self.second):
            _id(identifier)
        if self.first == self.second or not isinstance(self.status, TradeStatus):
            raise ValueError("invalid trade parties or status")
        if type(self.copper_from_first) is not int:
            raise ValueError("invalid net copper")
        if type(self.from_first) is not tuple or type(self.from_second) is not tuple:
            raise ValueError("trade handoffs must be tuples")
        handoffs = self.from_first + self.from_second
        if any(not isinstance(line, Handoff) for line in handoffs):
            raise ValueError("invalid handoff")
        if len({line.item_id for line in handoffs}) != len(handoffs):
            raise ValueError("duplicate trade line")
        if not (handoffs or self.copper_from_first):
            raise ValueError("empty trade")

    def copper_delta(self, owner_id: str) -> int:
        if owner_id == self.first:
            return -self.copper_from_first
        if owner_id == self.second:
            return self.copper_from_first
        return 0


@dataclass(frozen=True, slots=True)
class Inventory:
    """State after an inventory operation, suitable for event payload serialization.

    The caller supplies authoritative actor IDs, prices, and approved repair
    outcomes, and persists changes using campaign revision checks. A reservation
    holds the selected assets and funds. Commit checks physical capacity against
    the current snapshot, so a failed commit leaves the reservation available
    to retry after inventory changes or to cancel.
    """

    accounts: tuple[Account, ...]
    items: tuple[Item, ...] = ()
    trades: tuple[Trade, ...] = ()

    def __post_init__(self) -> None:
        for collection, record_type in (
            (self.accounts, Account), (self.items, Item), (self.trades, Trade)
        ):
            if type(collection) is not tuple or any(
                not isinstance(record, record_type) for record in collection
            ):
                raise ValueError("invalid inventory collection")
        accounts = {account.owner_id: account for account in self.accounts}
        items = {item.item_id: item for item in self.items}
        if len(accounts) != len(self.accounts) or len(items) != len(self.items):
            raise ValueError("duplicate account or item")
        if len({trade.trade_id for trade in self.trades}) != len(self.trades):
            raise ValueError("duplicate trade")
        contents_bulk = dict.fromkeys(items, 0)
        for item in self.items:
            if item.owner_id not in accounts:
                raise ValueError("unknown item owner")
            parent_id = item.container_id
            visited = {item.item_id}
            while parent_id is not None:
                parent = items.get(parent_id)
                if (
                    parent is None or parent.owner_id != item.owner_id
                    or parent.capacity_tenths is None or parent_id in visited
                ):
                    raise ValueError("invalid container hierarchy")
                visited.add(parent_id)
                contents_bulk[parent_id] += item.quantity * item.bulk_tenths
                parent_id = parent.container_id
        for item in self.items:
            if item.capacity_tenths is not None and contents_bulk[item.item_id] > item.capacity_tenths:
                raise ValueError("container exceeds capacity")
        for account in self.accounts:
            carried = [item for item in self.items if item.owner_id == account.owner_id]
            if sum(i.hold_hands for i in carried if i.placement is Placement.HELD) > account.hands:
                raise ValueError("insufficient free hands")
            bulk = sum(i.bulk_tenths * i.quantity for i in carried) // 10
            if account.strength is not None and bulk > 10 + account.strength:
                raise ValueError("owner exceeds maximum Bulk")
            self.available_copper(account.owner_id)
        self._reserved_ids()
        if any(
            trade.first not in accounts or trade.second not in accounts for trade in self.trades
        ):
            raise ValueError("unknown trade party")

    def account(self, owner_id: str) -> Account:
        for account in self.accounts:
            if account.owner_id == owner_id:
                return account
        raise ValueError("unknown owner")

    def item(self, item_id: str) -> Item:
        for item in self.items:
            if item.item_id == item_id:
                return item
        raise ValueError("unknown item")

    def trade(self, trade_id: str) -> Trade:
        for trade in self.trades:
            if trade.trade_id == trade_id:
                return trade
        raise ValueError("unknown trade")

    def bulk(self, owner_id: str) -> int:
        self.account(owner_id)
        return sum(i.bulk_tenths * i.quantity for i in self.items if i.owner_id == owner_id) // 10

    def encumbered(self, owner_id: str) -> bool:
        strength = self.account(owner_id).strength
        return strength is not None and self.bulk(owner_id) > 5 + strength

    def available_copper(self, owner_id: str) -> int:
        available = self.account(owner_id).copper - sum(
            max(0, -trade.copper_delta(owner_id))
            for trade in self.trades if trade.status is TradeStatus.RESERVED
        )
        if available < 0:
            raise ValueError("insufficient available copper")
        return available

    def _family(self, item_id: str) -> set[str]:
        family = {item_id}
        pending = [item_id]
        while pending:
            parent = pending.pop()
            children = [item.item_id for item in self.items if item.container_id == parent]
            family.update(children)
            pending.extend(children)
        return family

    def _trade_items(self, trade: Trade) -> dict[str, Item]:
        updates: dict[str, Item] = {}
        existing = {item.item_id for item in self.items}
        for owner, recipient, lines in (
            (trade.first, trade.second, trade.from_first),
            (trade.second, trade.first, trade.from_second),
        ):
            for line in lines:
                item = self.item(line.item_id)
                family = self._family(item.item_id)
                if item.owner_id != owner or line.quantity > item.quantity or family & updates.keys():
                    raise ValueError("invalid handoff owner, quantity, or overlapping container")
                if line.quantity < item.quantity:
                    if line.split_id is None or line.split_id in existing or line.split_id in updates:
                        raise ValueError("partial handoff requires a unique split ID")
                    updates[item.item_id] = replace(item, quantity=item.quantity - line.quantity)
                    moved_id = line.split_id
                else:
                    if line.split_id is not None:
                        raise ValueError("complete handoff retains the original ID")
                    moved_id = item.item_id
                updates[moved_id] = replace(
                    item, item_id=moved_id, owner_id=recipient, quantity=line.quantity,
                    placement=Placement.CARRIED, container_id=None,
                )
                for child_id in family - {item.item_id}:
                    updates[child_id] = replace(self.item(child_id), owner_id=recipient)
        return updates

    def _reserved_ids(self) -> set[str]:
        reserved: set[str] = set()
        for trade in self.trades:
            if trade.status is TradeStatus.RESERVED:
                updates = self._trade_items(trade)
                if reserved & updates.keys():
                    raise ValueError("item already reserved")
                reserved.update(updates)
        return reserved

    def _require_unreserved(self, *item_ids: str) -> None:
        if self._reserved_ids().intersection(item_ids):
            raise ValueError("item already reserved")

    def place(
        self, owner_id: str, item_id: str, placement: Placement, container_id: str | None = None
    ) -> "Inventory":
        item = self.item(item_id)
        if owner_id != item.owner_id:
            raise ValueError("item belongs to another owner")
        self._require_unreserved(*self._family(item_id))
        if container_id is not None:
            self._require_unreserved(container_id)
        if placement in (Placement.HELD, Placement.WORN) and item.durability is not None:
            if item.durability.broken or item.durability.destroyed:
                raise ValueError("damaged item cannot be equipped")
        return self._replace_item(replace(item, placement=placement, container_id=container_id))

    def _replace_item(self, item: Item) -> "Inventory":
        return replace(self, items=tuple(item if old.item_id == item.item_id else old for old in self.items))

    def reserve(self, trade: Trade) -> "Inventory":
        if trade.status is not TradeStatus.RESERVED:
            raise ValueError("new trade must be reserved")
        for old in self.trades:
            if old.trade_id == trade.trade_id:
                if replace(old, status=TradeStatus.RESERVED) != trade:
                    raise ValueError("trade ID has different terms")
                return self
        state = replace(self, trades=(*self.trades, trade))
        state.commit(trade.trade_id)
        return state

    def _finish_trade(self, trade: Trade, status: TradeStatus) -> tuple[Trade, ...]:
        return tuple(
            replace(old, status=status) if old.trade_id == trade.trade_id else old
            for old in self.trades
        )

    def commit(self, trade_id: str) -> "Inventory":
        trade = self.trade(trade_id)
        if trade.status is TradeStatus.COMMITTED:
            return self
        if trade.status is not TradeStatus.RESERVED:
            raise ValueError("trade is cancelled")
        updates = self._trade_items(trade)
        items = tuple(updates.pop(item.item_id, item) for item in self.items) + tuple(updates.values())
        accounts = tuple(
            replace(account, copper=account.copper + trade.copper_delta(account.owner_id))
            for account in self.accounts
        )
        return Inventory(accounts, items, self._finish_trade(trade, TradeStatus.COMMITTED))

    def cancel(self, trade_id: str) -> "Inventory":
        trade = self.trade(trade_id)
        if trade.status is TradeStatus.COMMITTED:
            raise ValueError("trade is committed")
        return replace(self, trades=self._finish_trade(trade, TradeStatus.CANCELLED))

    def transfer(
        self, trade_id: str, owner_id: str, recipient: str, item: Handoff,
    ) -> "Inventory":
        trade = Trade(trade_id, owner_id, recipient, from_first=(item,))
        return self.reserve(trade).commit(trade_id)

    def purchase(
        self, trade_id: str, buyer: str, seller: str, item: Handoff, unit_price_copper: int
    ) -> "Inventory":
        _integer(unit_price_copper)
        trade = Trade(
            trade_id, buyer, seller, from_second=(item,),
            copper_from_first=item.quantity * unit_price_copper,
        )
        return self.reserve(trade).commit(trade_id)

    def damage(self, item_id: str, amount: int) -> "Inventory":
        item = self.item(item_id)
        self._require_unreserved(item_id)
        if item.durability is None:
            raise ValueError("item has no durability")
        return self._replace_item(replace(item, durability=item.durability.damage(amount)))

    def repair(
        self, owner_id: str, item_id: str, amount: int,
        *, price_copper: int = 0, payee: str | None = None,
    ) -> "Inventory":
        _integer(price_copper)
        self._require_unreserved(item_id)
        item = self.item(item_id)
        if owner_id != item.owner_id or item.durability is None:
            raise ValueError("item cannot be repaired by this owner")
        if price_copper and (payee is None or payee == owner_id):
            raise ValueError("paid repair requires another recipient")
        if payee is not None:
            self.account(payee)
        if price_copper > self.available_copper(owner_id):
            raise ValueError("insufficient available copper")
        state = self._replace_item(replace(item, durability=item.durability.repair(amount)))
        accounts = tuple(
            replace(account, copper=account.copper - price_copper) if account.owner_id == owner_id
            else replace(account, copper=account.copper + price_copper) if account.owner_id == payee
            else account
            for account in self.accounts
        )
        return replace(state, accounts=accounts)

    def to_json(self) -> str:
        return json.dumps({"version": 1, **asdict(self)}, sort_keys=True)

    @classmethod
    def from_json(cls, value: str) -> "Inventory":
        data = json.loads(value)
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "accounts", "items", "trades"}
            or type(data["version"]) is not int or data["version"] != 1
            or any(not isinstance(data[key], list) for key in ("accounts", "items", "trades"))
        ):
            raise ValueError("invalid inventory snapshot")
        try:
            accounts = tuple(Account(**record) for record in data["accounts"])
            items = []
            for record in data["items"]:
                record["placement"] = Placement(record["placement"])
                if record["durability"] is not None:
                    record["durability"] = Durability(**record["durability"])
                items.append(Item(**record))
            trades = []
            for record in data["trades"]:
                record["status"] = TradeStatus(record["status"])
                for key in ("from_first", "from_second"):
                    if not isinstance(record[key], list):
                        raise ValueError("invalid snapshot handoffs")
                    record[key] = tuple(Handoff(**line) for line in record[key])
                trades.append(Trade(**record))
            return cls(accounts, tuple(items), tuple(trades))
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid inventory snapshot record") from exc
