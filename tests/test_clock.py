from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from ttrpg_engine.contracts import MAX_INTEGER
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.time import (
    SECONDS_PER_DAY,
    Calendar,
    CalendarDate,
    ClockError,
    ClockState,
    Occurrence,
    apply_clock_event,
    next_advance,
    replay_clock,
)


class ClockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = ClockState()
        self.history: list[EventEnvelope] = []

    def append(
        self, kind: str, payload: dict[str, Any], tick: int | None = None,
        visibility: str = "secret",
    ) -> None:
        sequence = len(self.history) + 1
        event = EventEnvelope(
            schema_version=1,
            event_id=f"event-{sequence}",
            campaign_id="synthetic-campaign",
            sequence=sequence,
            causation_id=None,
            actor_id="synthetic-gm",
            rules_version="calendar-v1",
            in_world_time=self.state.tick if tick is None else tick,
            visibility=visibility,
            receipt_id=None,
            event_type=kind,
            payload=payload,
            rules_source="synthetic campaign clock",
        )
        self.state = apply_clock_event(self.state, event)
        self.history.append(event)

    def schedule(
        self, identifier: str, tick: int, repeat: int | None = None, interrupts: bool = False,
    ) -> None:
        self.append("clock.scheduled", {
            "schedule_id": identifier, "due_at": tick, "repeat_every": repeat,
            "interrupts": interrupts,
        })

    def advance(self, target: int) -> list[Occurrence]:
        due = []
        while self.state.interrupt is None:
            step = next_advance(self.state, target)
            if step is None:
                break
            self.append(step.event_type, dict(step.payload), step.in_world_time)
            if step.event_type == "clock.occurrence_due":
                due.append(Occurrence(step.in_world_time, str(step.payload["schedule_id"])))
        return due

    def restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            history_path = Path(directory) / "campaign.jsonl"
            history_path.write_text(
                "".join(event.canonical_json() + "\n" for event in self.history), encoding="utf-8",
            )
            with history_path.open(encoding="utf-8") as history_file:
                events = (EventEnvelope(**json.loads(line)) for line in history_file)
                self.state = replay_clock("synthetic-campaign", events)

    def test_calendar_rollover_and_replay(self) -> None:
        self.append("clock.calendar_configured", {"month_lengths": [2, 3], "epoch_year": 12})
        self.advance(2 * SECONDS_PER_DAY + 3661)
        self.assertEqual(self.state.calendar.at(self.state.tick), CalendarDate(12, 2, 1, 1, 1, 1))
        self.advance(5 * SECONDS_PER_DAY)
        self.assertEqual(self.state.calendar.at(self.state.tick), CalendarDate(13, 1, 1, 0, 0, 0))
        before = self.state
        self.restart()
        self.assertEqual(self.state, before)

    def test_deadline_and_immunity_survive_restart_and_run_once(self) -> None:
        self.schedule("deadline", 20)
        self.schedule("immunity-expiry", 60)
        self.advance(19)
        original = self.state
        self.append("check.resolved", {"recorded_at": "2040-07-23T05:00:00Z"}, visibility="public")
        self.restart()
        self.assertEqual(self.state, original)

        self.assertEqual(self.advance(20), [Occurrence(20, "deadline")])
        self.restart()
        self.assertEqual(self.advance(20), [])
        self.assertEqual(self.advance(60), [Occurrence(60, "immunity-expiry")])
        self.restart()
        self.assertEqual(self.advance(61), [])

    def test_order_recurrence_and_interrupt_survive_restart(self) -> None:
        self.schedule("z", 5)
        self.schedule("a", 5, repeat=3)
        self.schedule("decision", 5, interrupts=True)

        self.assertEqual(self.advance(20), [Occurrence(5, "a"), Occurrence(5, "decision")])
        self.assertEqual(self.state.tick, 5)
        self.restart()
        self.assertEqual(self.state.interrupt, Occurrence(5, "decision"))
        with self.assertRaises(ClockError):
            next_advance(self.state, 20)
        with self.assertRaises(ClockError):
            self.append("clock.interrupt_cleared", {"schedule_id": "decision", "due_at": 6})
        self.append("clock.interrupt_cleared", {"schedule_id": "decision", "due_at": 5})
        self.assertEqual(
            self.advance(11), [Occurrence(5, "z"), Occurrence(8, "a"), Occurrence(11, "a")],
        )
        self.append("clock.cancelled", {"schedule_id": "a"})
        self.restart()
        self.assertEqual(self.advance(20), [])
        with self.assertRaises(ClockError):
            self.schedule("a", 21)
        with self.assertRaises(ClockError):
            self.append("clock.cancelled", {"schedule_id": "a"})

    def test_rejects_out_of_order_and_forged_clock_events(self) -> None:
        self.schedule("a", 4)
        self.schedule("b", 4)
        with self.assertRaises(ClockError):
            self.append("clock.advanced", {}, 5)
        with self.assertRaises(ClockError):
            self.append("clock.occurrence_due", {"schedule_id": "a"})
        with self.assertRaises(ClockError):
            self.append("check.resolved", {}, 4, "public")
        self.append("clock.advanced", {}, 4)
        with self.assertRaises(ClockError):
            self.append("clock.occurrence_due", {"schedule_id": "b"})
        with self.assertRaises(ClockError):
            self.append("clock.occurrence_due", {"schedule_id": "a"}, visibility="public")
        with self.assertRaises(ClockError):
            self.append("clock.unknown", {})
        with self.assertRaises(ClockError):
            next_advance(self.state, 3)
        self.assertEqual(self.advance(4), [Occurrence(4, "a"), Occurrence(4, "b")])
        with self.assertRaises(ClockError):
            self.append("clock.occurrence_due", {"schedule_id": "a"})

    def test_invalid_input_and_time_limit(self) -> None:
        with self.assertRaises(ClockError):
            Calendar(())
        with self.assertRaises(ClockError):
            Calendar((0,))
        with self.assertRaises(ClockError):
            Calendar(epoch_year=0)
        with self.assertRaises(ClockError):
            self.schedule("!invalid", 0)
        with self.assertRaises(ClockError):
            self.schedule("past", -1)
        with self.assertRaises(ClockError):
            self.schedule("repeat", 0, repeat=0)
        with self.assertRaises(ClockError):
            self.append("clock.scheduled", {})
        with self.assertRaises(ClockError):
            self.append("clock.cancelled", {})
        with self.assertRaises(ClockError):
            self.append("clock.scheduled", {
                "schedule_id": "valid", "due_at": 0, "repeat_every": None, "interrupts": 1,
            })
        with self.assertRaises(ClockError):
            next_advance(self.state, MAX_INTEGER + 1)
        self.schedule("last", MAX_INTEGER, repeat=1)
        self.assertEqual(self.advance(MAX_INTEGER), [Occurrence(MAX_INTEGER, "last")])
        self.assertEqual(self.state.pending, ())
        with self.assertRaises(ClockError):
            self.append("clock.calendar_configured", {"month_lengths": [1], "epoch_year": 1})
        with self.assertRaises(ClockError):
            replay_clock("other-campaign", self.history)


if __name__ == "__main__":
    unittest.main()
