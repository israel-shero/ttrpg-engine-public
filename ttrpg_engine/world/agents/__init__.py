"""Deterministic replay of private NPC and faction decisions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ttrpg_engine.contracts import IDENTIFIER, MAX_INTEGER
from ttrpg_engine.events import EventEnvelope, EventLog


class AgentError(ValueError):
    """Invalid NPC schedule, knowledge, or resource transition."""


class DecisionSource(StrEnum):
    AUTHORED = "authored"
    DETERMINISTIC = "deterministic"
    RANDOMIZED = "randomized"


class Disposition(StrEnum):
    WORK = "work"
    REFUSE = "refuse"
    DEPART = "depart"


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise AgentError("invalid agent-domain identifier")
    return value


def _amount(value: object, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= MAX_INTEGER:
        raise AgentError("invalid resource or time quantity")
    return value


@dataclass(frozen=True, slots=True)
class Actor:
    id: str
    faction_id: str | None = None
    goals: tuple[str, ...] = ()
    obligations: tuple[str, ...] = ()
    relationships: tuple[str, ...] = ()
    knowledge: frozenset[str] = frozenset()
    resources: Mapping[str, int] = field(default_factory=dict)
    departed: bool = False

    def __post_init__(self) -> None:
        _identifier(self.id)
        if self.faction_id is not None:
            _identifier(self.faction_id)
        for name in ("goals", "obligations", "relationships"):
            object.__setattr__(self, name, tuple(_identifier(item) for item in getattr(self, name)))
        object.__setattr__(self, "knowledge", frozenset(_identifier(fact) for fact in self.knowledge))
        object.__setattr__(self, "resources", MappingProxyType({
            _identifier(name): _amount(value) for name, value in self.resources.items()
        }))


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    id: str
    actor_id: str
    start: int
    end: int
    requires_fact: str | None = None

    def __post_init__(self) -> None:
        _identifier(self.id)
        _identifier(self.actor_id)
        _amount(self.start)
        _amount(self.end, self.start + 1)
        if self.requires_fact is not None:
            _identifier(self.requires_fact)


class AgentState:
    """Trusted reducer. Feed only authorized, persisted records for one campaign."""

    def __init__(self, campaign_id: str, actors: Iterable[Actor]) -> None:
        self._campaign_id = _identifier(campaign_id)
        self._actors: dict[str, Actor] = {}
        for actor in actors:
            if actor.id in self._actors:
                raise AgentError("duplicate actor")
            self._actors[actor.id] = actor
        self._pending: dict[str, ScheduledTask] = {}
        self._known_tasks: set[str] = set()
        self._receipts: set[str] = set()
        self._occupied_until: dict[str, int] = {}
        self._log = EventLog()

    def actor(self, actor_id: str) -> Actor:
        actor = self._actors.get(actor_id)
        if actor is None:
            raise AgentError("unknown actor")
        return actor

    def due(self, tick: int) -> tuple[ScheduledTask, ...]:
        _amount(tick)
        return tuple(sorted(
            (task for task in self._pending.values() if task.start <= tick),
            key=lambda task: (task.start, task.actor_id, task.id),
        ))

    def apply(self, event: EventEnvelope) -> None:
        if event.campaign_id != self._campaign_id:
            raise AgentError("event belongs to another campaign")
        if any(task.start < event.in_world_time for task in self._pending.values()):
            raise AgentError("an outstanding task must be resolved before advancing")
        if not event.event_type.startswith("agent."):
            self._log.append(event)
            return
        if event.visibility != "secret":
            raise AgentError("agent events require private visibility")
        actor = self.actor(event.actor_id)
        if actor.departed:
            raise AgentError("actor has departed")

        payload = event.payload
        if event.event_type == "agent.scheduled":
            if (set(payload) != {"task_id", "start", "end", "requires_fact"}
                    or event.receipt_id is not None):
                raise AgentError("invalid task declaration")
            task = ScheduledTask(_identifier(payload["task_id"]), actor.id, payload["start"],
                                 payload["end"], payload["requires_fact"])
            if (task.start < max(event.in_world_time, self._occupied_until.get(actor.id, 0))
                    or task.id in self._known_tasks or any(
                entry.actor_id == actor.id and max(entry.start, task.start) < min(entry.end, task.end)
                for entry in self._pending.values()
            )):
                raise AgentError("schedule conflicts with current or previous obligations")
            self._log.append(event)
            self._pending[task.id] = task
            self._known_tasks.add(task.id)
        elif event.event_type == "agent.learned":
            if set(payload) != {"fact_id"} or event.receipt_id is not None:
                raise AgentError("invalid knowledge record")
            updated = replace(actor, knowledge=actor.knowledge | {_identifier(payload["fact_id"])})
            self._log.append(event)
            self._actors[actor.id] = updated
        elif event.event_type == "agent.resolved":
            self._resolve(event, actor, payload)
        else:
            raise AgentError("unknown agent event")

    def _resolve(self, event: EventEnvelope, actor: Actor, payload: Mapping[str, Any]) -> None:
        if set(payload) != {"task_id", "disposition", "source", "resource_deltas"}:
            raise AgentError("invalid decision fields")
        task = self._pending.get(_identifier(payload["task_id"]))
        due = self.due(event.in_world_time)
        if (task is None or task.actor_id != actor.id or event.in_world_time != task.start
                or not due or due[0] != task):
            raise AgentError("decision requires a matching task at its scheduled tick")
        try:
            source = DecisionSource(payload["source"])
            disposition = Disposition(payload["disposition"])
        except ValueError as error:
            raise AgentError("invalid decision provenance or disposition") from error
        if (source is DecisionSource.RANDOMIZED) != (event.receipt_id is not None):
            raise AgentError("randomized decisions require a committed receipt reference")
        if event.receipt_id in self._receipts:
            raise AgentError("decision receipt already used")
        if (disposition is Disposition.WORK and task.requires_fact is not None
                and task.requires_fact not in actor.knowledge):
            raise AgentError("actor lacks the knowledge required for this task")
        deltas = payload["resource_deltas"]
        if not isinstance(deltas, Mapping) or (deltas and disposition is not Disposition.WORK):
            raise AgentError("only work decisions may change resources")
        resources = dict(actor.resources)
        for name, delta in deltas.items():
            name = _identifier(name)
            if name not in resources:
                raise AgentError("unknown actor resource")
            resources[name] = _amount(resources[name] + _amount(delta, -MAX_INTEGER))

        updated = replace(actor, resources=resources, departed=disposition is Disposition.DEPART)
        self._log.append(event)
        self._actors[actor.id] = updated
        del self._pending[task.id]
        if disposition is Disposition.WORK:
            self._occupied_until[actor.id] = task.end
        if updated.departed:
            self._pending = {key: item for key, item in self._pending.items() if item.actor_id != actor.id}
        if event.receipt_id is not None:
            self._receipts.add(event.receipt_id)

    def public_view(self, approved_ids: Mapping[str, str]) -> tuple[dict[str, str], ...]:
        """Use observer-authorized IDs. Omit private agendas, holdings and schedules."""
        return tuple({"id": public_id} for public_id in sorted(
            public for actor_id, public in approved_ids.items() if actor_id in self._actors
        ))
