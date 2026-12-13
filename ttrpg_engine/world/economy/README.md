# World logistics and economy

The model tracks bulk stocks in fictional depots and travelling supply caches.
A commodity ID has one configured unit, such as a sack or a liter. Quantities
are whole units and time is integer in-world seconds from the campaign clock.
Copper is an integer accounting unit. Each `Price` defines copper per unit
for one commodity, and the trusted caller supplies the price agreed for that
trade. Transfers preserve the number of units at both depots. Purchases also
move copper from the buyer to the seller. Insufficient stock or copper rejects
the entire transition.

The wholesale ledger and the player inventory represent separate ownership
domains. Use the inventory system for physical character items, capacity and
Bulk. A future warehouse-to-inventory adapter must define an exact unit-to-item
conversion and atomically debit one domain and credit the other. A route's
authored cost and a supply purchase are independent. The caller authorizes any
route fare or toll as a separate transfer.

## World-time transitions

- A `StockFlow` accrues a fixed rate in units per period, carrying its fractional
  remainder across committed ticks. Production stops at the configured stock
  cap. Consumption is limited by inventory. Each outcome reports planned and
  applied units so callers can record discarded production or unmet demand.
  Unapplied units create no backlog.
- `next_supplied_step` reuses the geography and clock planner. It charges
  supplies only for progress during the authorized travel step, stopping at
  the clock schedule, an authored interruption, arrival, or the last second
  affordable with available supplies. Scheduled occurrences and authored
  interruptions take priority over a shortage at the same boundary. Supply
  rate phase follows total journey progress, including after resupply. The
  model charges no travel supplies for idle world time. Track idle consumption
  using a separate flow where the campaign needs it.
- A `StockShock` records an already determined stochastic gain or loss. It
  requires a receipt reference and consumes no randomness on application or
  replay. The trusted command layer must verify receipt binding, commit it
  once, and supply the recorded units.

These are immutable transitions. The caller must serialize them at the
campaign revision and persist their effects with the clock step, event,
idempotency key, and any receipt. Apply a flow through the tick at which
external stock movement or a rate change occurs before committing that change.
Coupled flows competing for stock or capacity require a documented ordering or
common scheduling cadence. Partitioning a single constant flow without
intervening stock changes yields the same final stock and fraction.

## Calibration limits

Use estimates appropriate to the fictional campaign. The model includes no
empirically fitted yields, automatic prices, currency conversions, credit,
spoilage distributions, or production input recipes. Production and consumption
are explicit sources and sinks. Rates and caps need separate calibration by
commodity and location. Tune time resolution if individual units are too
coarse for a meaningful shortage boundary. The implementation bounds stored
quantities and individual recorded flows to the contract's exact integer range
and calculates elapsed progress without per-second iteration.
