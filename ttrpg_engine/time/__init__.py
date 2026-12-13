"""Campaign time and schedules reduced from trusted event envelopes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER
from ttrpg_engine.events import EventEnvelope, EventLog

SECONDS_PER_DAY = 86_400


class ClockError(ValueError):
    """An invalid clock transition or calendar configuration."""


def _integer(value: object, label: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= MAX_INTEGER:
        raise ClockError(f"invalid {label}")
    return value


def _schedule_id(value: object) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ClockError("invalid schedule identifier")
    return value


@dataclass(frozen=True, slots=True)
class CalendarDate:
    year: int
    month: int
    day: int
    hour: int
    minute: int
    second: int


@dataclass(frozen=True, slots=True)
class Calendar:
    """Fixed month lengths repeat each year. Tick zero starts the epoch year."""

    month_lengths: tuple[int, ...] = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    epoch_year: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.month_lengths, tuple) or not self.month_lengths:
            raise ClockError("calendar must have a tuple of month lengths")
        for length in self.month_lengths:
            _integer(length, "month length", 1)
        _integer(self.epoch_year, "epoch year", 1)

    def at(self, tick: int) -> CalendarDate:
        days, seconds = divmod(_integer(tick, "campaign tick"), SECONDS_PER_DAY)
        years, day = divmod(days, sum(self.month_lengths))
        month = 1
        for length in self.month_lengths:
            if day < length:
                break
            day -= length
            month += 1
        hours, seconds = divmod(seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        return CalendarDate(self.epoch_year + years, month, day + 1, hours, minutes, seconds)


@dataclass(frozen=True, slots=True, order=True)
class Occurrence:
    due_at: int
    schedule_id: str


@dataclass(frozen=True, slots=True)
class Schedule:
    next_due: Occurrence
    repeat_every: int | None
    interrupts: bool


@dataclass(frozen=True, slots=True)
class ClockState:
    tick: int = 0
    calendar: Calendar = Calendar()
    pending: tuple[Schedule, ...] = ()
    used_ids: frozenset[str] = frozenset()
    interrupt: Occurrence | None = None
    calendar_configured: bool = False


@dataclass(frozen=True, slots=True)
class ClockStep:
    """A proposed event body for the enclosing trusted command transaction."""

    event_type: str
    in_world_time: int
    payload: Mapping[str, str | int]


def next_advance(state: ClockState, target_tick: int) -> ClockStep | None:
    """Plan one step toward an authorized target, including occurrences at the target.

    Persist each step alongside any associated effects, then plan from the new state.
    A step that lands on a due tick leaves its occurrences queued until consumed.
    After an interrupt, a fresh authorization supplies the next target.
    """
    target = _integer(target_tick, "target tick", state.tick)
    if state.interrupt is not None:
        raise ClockError("acknowledge the interrupt before advancing")
    if state.pending:
        due = state.pending[0].next_due
        if due.due_at == state.tick:
            return ClockStep(
                "clock.occurrence_due", state.tick,
                MappingProxyType({"schedule_id": due.schedule_id}),
            )
        target = min(target, due.due_at)
    if target != state.tick:
        return ClockStep("clock.advanced", target, MappingProxyType({}))
    return None


def apply_clock_event(state: ClockState, event: EventEnvelope) -> ClockState:
    """Apply a stored event or validate a proposed envelope before appending it.

    Every event outside this domain must carry the current campaign tick.
    Clock records use the trusted GM event surface because they can reveal hidden
    schedules and decision points.
    """
    kind = event.event_type
    payload = event.payload
    if kind.startswith("clock.") and event.visibility != "secret":
        raise ClockError("clock records require secret visibility")

    if kind in ("clock.advanced", "clock.occurrence_due"):
        step = next_advance(state, event.in_world_time)
        if step is None or step != ClockStep(kind, event.in_world_time, payload):
            raise ClockError("event does not match the next permitted clock step")
        if kind == "clock.advanced":
            return replace(state, tick=step.in_world_time)

        scheduled, *remaining = state.pending
        due = scheduled.next_due
        if scheduled.repeat_every is not None:
            following = due.due_at + scheduled.repeat_every
            if following <= MAX_INTEGER:
                remaining.append(replace(scheduled, next_due=replace(due, due_at=following)))
        return replace(
            state,
            pending=tuple(sorted(remaining, key=lambda entry: entry.next_due)),
            interrupt=due if scheduled.interrupts else None,
        )

    if event.in_world_time != state.tick:
        raise ClockError("only an explicit advance may change the campaign tick")

    match kind:
        case "clock.calendar_configured":
            if (
                state.tick or state.calendar_configured
                or payload.keys() != {"month_lengths", "epoch_year"}
            ):
                raise ClockError("configure the calendar once, at the campaign epoch")
            return replace(
                state,
                calendar=Calendar(payload["month_lengths"], payload["epoch_year"]),
                calendar_configured=True,
            )
        case "clock.scheduled":
            if payload.keys() != {"schedule_id", "due_at", "repeat_every", "interrupts"}:
                raise ClockError("invalid schedule fields")
            schedule_id = _schedule_id(payload["schedule_id"])
            if schedule_id in state.used_ids:
                raise ClockError("schedule identifier has already been used")
            due_at = _integer(payload["due_at"], "due tick", state.tick)
            repeat = payload["repeat_every"]
            if repeat is not None:
                repeat = _integer(repeat, "repeat interval", 1)
            interrupts = payload["interrupts"]
            if type(interrupts) is not bool:
                raise ClockError("interrupts must be a boolean")
            entry = Schedule(Occurrence(due_at, schedule_id), repeat, interrupts)
            return replace(
                state,
                pending=tuple(sorted((*state.pending, entry), key=lambda item: item.next_due)),
                used_ids=state.used_ids | {schedule_id},
            )
        case "clock.cancelled":
            if payload.keys() != {"schedule_id"}:
                raise ClockError("invalid cancellation fields")
            schedule_id = _schedule_id(payload["schedule_id"])
            pending = tuple(
                entry for entry in state.pending if entry.next_due.schedule_id != schedule_id
            )
            if len(pending) == len(state.pending):
                raise ClockError("no pending schedule to cancel")
            return replace(state, pending=pending)
        case "clock.interrupt_cleared":
            if state.interrupt is None or payload != {
                "schedule_id": state.interrupt.schedule_id, "due_at": state.interrupt.due_at,
            } or type(payload["due_at"]) is not int:
                raise ClockError("acknowledgement must identify the pending interrupt")
            return replace(state, interrupt=None)
        case _:
            if kind.startswith("clock."):
                raise ClockError("unknown clock event")
            return state


def replay_clock(campaign_id: str, events: Iterable[EventEnvelope]) -> ClockState:
    """Replay the complete persisted campaign history in sequence order."""
    state = ClockState()
    log = EventLog()
    for event in events:
        if event.campaign_id != campaign_id:
            raise ClockError("event belongs to another campaign")
        log.append(event)
        state = apply_clock_event(state, event)
    return state
