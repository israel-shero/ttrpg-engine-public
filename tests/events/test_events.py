import unittest
from dataclasses import replace
from unittest.mock import patch
from ttrpg_engine.events import EventEnvelope, EventLog, Reducer, state_checksum, EventError


class SimpleReducer(Reducer):
    def initial_state(self, campaign_id):
        return {"campaign": campaign_id, "hp": 0, "events": []}

    def apply(self, state, event):
        new = dict(state)
        new["events"] = list(state["events"]) + [event.event_id]
        if event.event_type == "damage":
            new["hp"] = state["hp"] - event.payload["amount"]
        elif event.event_type in ("heal", "correction"):
            new["hp"] = state["hp"] + event.payload["amount"]
        return new


class EventTests(unittest.TestCase):
    def make(self, seq, etype="note", payload=None, time=0, receipt=None, cause=None):
        return EventEnvelope(
            schema_version=1, event_id=f"e{seq}", campaign_id="c1", sequence=seq,
            causation_id=cause, actor_id="actor", rules_version="v1", rules_source="Synthetic rules v1",
            in_world_time=time, visibility="public", receipt_id=receipt,
            event_type=etype, payload=payload or {},
        )

    def test_append_and_replay(self):
        log = EventLog()
        log.append(self.make(1, "damage", {"amount": 5}, time=1))
        log.append(self.make(2, "heal", {"amount": 2}, time=2))
        snap = log.snapshot("c1", SimpleReducer())
        self.assertEqual(snap.sequence, 2)
        self.assertEqual(snap.state["hp"], -3)
        self.assertEqual(snap.checksum, state_checksum(snap.state))

    def test_replay_deterministic(self):
        log = EventLog()
        log.append(self.make(1, "damage", {"amount": 5}))
        r = SimpleReducer()
        with patch("secrets.randbelow", side_effect=AssertionError("replay drew dice")):
            s1 = log.snapshot("c1", r)
            s2 = log.snapshot("c1", r)
        self.assertEqual(s1.checksum, s2.checksum)

    def test_duplicate_sequence_rejected(self):
        log = EventLog()
        log.append(self.make(1))
        with self.assertRaises(EventError):
            log.append(replace(self.make(1), event_id="different"))

    def test_gap_sequence_rejected(self):
        log = EventLog()
        with self.assertRaises(EventError):
            log.append(self.make(2))

    def test_time_backwards_rejected(self):
        log = EventLog()
        log.append(self.make(1, time=5))
        with self.assertRaises(EventError):
            log.append(self.make(2, time=3))

    def test_invalid_envelope(self):
        with self.assertRaises(EventError):
            EventEnvelope(schema_version=2, event_id="x", campaign_id="c", sequence=1,
                         causation_id=None, actor_id="a", rules_version="v", in_world_time=0,
                         visibility="public", receipt_id=None, event_type="t", payload={}, rules_source="Synthetic rules v1")

    def test_correction_event_preserves_original(self):
        log = EventLog()
        original = log.append(self.make(1, "damage", {"amount": 5}))
        original_hash = original.event_hash()
        log.append(self.make(2, "correction", {"corrects": "e1", "amount": 5}, cause="e1"))
        self.assertEqual(log.events("c1")[0].event_hash(), original_hash)
        self.assertEqual(log.snapshot("c1", SimpleReducer()).state["hp"], 0)

    def test_event_and_snapshot_are_deeply_immutable(self):
        payload = {"nested": ["original"]}
        event = self.make(1, payload=payload, receipt="receipt-1")
        original = event.event_hash()
        payload["nested"].append("changed")
        event.to_canonical_dict()["payload"]["nested"].append("also changed")
        with self.assertRaises(TypeError):
            event.payload["nested"][0] = "changed"
        self.assertEqual(event.event_hash(), original)
        self.assertEqual(EventEnvelope(**event.to_canonical_dict()), event)
        self.assertEqual(event.to_canonical_dict()["rules_source"], "Synthetic rules v1")
        self.assertEqual(event.to_canonical_dict()["receipt_id"], "receipt-1")
        log = EventLog()
        log.append(event)
        state = log.snapshot("c1", SimpleReducer()).state
        with self.assertRaises(TypeError):
            state["hp"] = 1

    def test_invalid_causation(self):
        log = EventLog()
        log.append(self.make(1))
        with self.assertRaises(EventError):
            log.append(replace(self.make(1, cause="e1"), campaign_id="c2", event_id="other"))
        with self.assertRaises(EventError):
            log.append(self.make(2, cause="missing"))
        with self.assertRaises(EventError):
            log.append(self.make(2, "correction", {"corrects": "e1"}))
        self.assertEqual(len(log.events()), 1)

    def test_bad_types_cannot_be_canonicalized(self):
        for changes in (
            {"schema_version": True}, {"sequence": True}, {"actor_id": 42},
            {"payload": {1: "numeric key"}}, {"payload": {"amount": float("nan")}},
            {"payload": {"text": '\ud800'}}, {"rules_source": ""},
        ):
            with self.subTest(changes=changes), self.assertRaises(EventError):
                replace(self.make(1), **changes)


if __name__ == "__main__":
    unittest.main()
