import json
import unittest

from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.world.agents import Actor, AgentError, AgentState


def event(sequence, actor, kind, payload, *, tick=0, receipt=None, visibility="secret"):
    return EventEnvelope(
        1, f"event-{sequence}", "synthetic", sequence, None, actor, "v1",
        tick, visibility, receipt, f"agent.{kind}", payload, "Synthetic world rules",
    )


def schedule(sequence, actor, task, start, end, fact=None, **metadata):
    return event(sequence, actor, "scheduled", {
        "task_id": task, "start": start, "end": end, "requires_fact": fact,
    }, **metadata)


def resolve(sequence, actor, task, *, tick, outcome="work", source="deterministic",
            receipt=None, deltas=None):
    return event(sequence, actor, "resolved", {
        "task_id": task, "disposition": outcome, "source": source,
        "resource_deltas": {} if deltas is None else deltas,
    }, tick=tick, receipt=receipt)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.actors = (
            Actor("keeper", faction_id="guild", goals=("private-goal",),
                  obligations=("private-obligation",), relationships=("guild",), resources={"stock": 3}),
            Actor("guild", resources={"stock": 8}, knowledge=frozenset({"ledger"})),
        )
        self.state = AgentState("synthetic", self.actors)

    def test_knowledge_is_isolated_and_independent_work_replays(self):
        reserved = schedule(1, "keeper", "audit", 4, 8, "ledger")
        update = event(2, "keeper", "learned", {"fact_id": "ledger"}, tick=3)
        outcome = resolve(3, "keeper", "audit", tick=4, deltas={"stock": -2})
        self.state.apply(reserved)
        self.assertNotIn("ledger", self.state.actor("keeper").knowledge)
        with self.assertRaisesRegex(AgentError, "lacks the knowledge"):
            self.state.apply(resolve(2, "keeper", "audit", tick=4))
        self.state.apply(update)
        self.state.apply(outcome)
        self.assertEqual(self.state.actor("keeper").resources, {"stock": 1})
        self.assertEqual(self.state.actor("guild").resources, {"stock": 8})
        replay = AgentState("synthetic", self.actors)
        for record in (reserved, update, outcome):
            replay.apply(EventEnvelope(**json.loads(record.canonical_json())))
        self.assertEqual(replay.actor("keeper"), self.state.actor("keeper"))
        self.assertEqual(replay.due(10), ())

    def test_order_conflicts_and_impossible_spend(self):
        self.state.apply(schedule(1, "keeper", "audit", 4, 9))
        with self.assertRaises(AgentError):
            self.state.apply(schedule(2, "keeper", "conflict", 8, 10))
        self.state.apply(schedule(2, "guild", "orders", 4, 8))
        self.assertEqual([task.id for task in self.state.due(4)], ["orders", "audit"])
        for invalid in (
            resolve(3, "keeper", "audit", tick=4),
            resolve(3, "guild", "orders", tick=5),
            resolve(3, "guild", "orders", tick=4, deltas={"stock": -9}),
        ):
            with self.assertRaises(AgentError):
                self.state.apply(invalid)
        self.state.apply(resolve(3, "guild", "orders", tick=4))
        self.state.apply(resolve(4, "keeper", "audit", tick=4))
        with self.assertRaises(AgentError):
            self.state.apply(schedule(5, "keeper", "overlap", 7, 10, tick=4))

    def test_authored_refusal_departure_and_public_visibility(self):
        self.state.apply(schedule(1, "keeper", "first", 2, 3))
        self.state.apply(schedule(2, "keeper", "second", 4, 5))
        self.state.apply(schedule(3, "keeper", "third", 6, 7))
        with self.assertRaises(AgentError):
            self.state.apply(resolve(4, "keeper", "first", tick=2, outcome="refuse",
                                     source="authored", deltas={"stock": 1}))
        self.state.apply(resolve(4, "keeper", "first", tick=2, outcome="refuse", source="authored"))
        self.state.apply(resolve(5, "keeper", "second", tick=4, outcome="depart", source="authored"))
        self.assertTrue(self.state.actor("keeper").departed)
        self.assertEqual(self.state.due(6), ())
        self.assertEqual(self.state.public_view({"keeper": "public-1"}), ({"id": "public-1"},))
        with self.assertRaises(AgentError):
            self.state.apply(schedule(6, "keeper", "return", 7, 8, tick=4))

    def test_randomized_decision_requires_unique_receipt_and_private_records(self):
        with self.assertRaises(AgentError):
            self.state.apply(schedule(1, "keeper", "first", 2, 3, visibility="public"))
        self.state.apply(schedule(1, "keeper", "first", 2, 3))
        self.state.apply(schedule(2, "keeper", "second", 4, 5))
        with self.assertRaises(AgentError):
            self.state.apply(resolve(3, "keeper", "first", tick=2, source="randomized"))
        self.state.apply(resolve(3, "keeper", "first", tick=2, source="randomized",
                                 receipt="receipt-1"))
        with self.assertRaises(AgentError):
            self.state.apply(resolve(4, "keeper", "second", tick=4, source="randomized",
                                     receipt="receipt-1"))
        self.assertEqual(self.state.due(4)[0].id, "second")
