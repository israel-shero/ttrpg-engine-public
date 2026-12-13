"""Receipt-linked public narrative updates authored in trusted GM scope."""

from typing import Any
from uuid import uuid4

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, Role, Visibility
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository

ACTION = "continuity.record"
VERSION = "continuity-v1"


def record_update(
    repository: SQLiteRepository | PostgresRepository, command: Command, access: ActorAccess,
) -> dict[str, Any]:
    """Record one reviewed player-facing update per public mechanical receipt."""
    if access.role is not Role.TRUSTED_GM or access.campaign_id != command.campaign_id:
        raise ContractError(ErrorCode.FORBIDDEN, "narrative update unavailable")
    text = command.parameters.get("text")
    source = command.parameters.get("source_receipt")
    if (
        command.action != ACTION or command.rules_version != VERSION
        or command.visibility is not Visibility.PUBLIC or command.target_id is not None
        or command.parameters.keys() != {"text", "source_receipt"}
        or not isinstance(text, str) or not text.strip() or len(text) > 2000
        or not isinstance(source, str) or not source or len(source) > 128
    ):
        raise ContractError(ErrorCode.INVALID_COMMAND, "invalid narrative update")
    with repository.transaction() as tx:
        previous = tx.reserve(command)
        if previous is not None:
            return previous
        history = tx.events(command.campaign_id)
        linked = next((event for event in history if event.receipt_id == source), None)
        if (
            linked is None or linked.visibility != Visibility.PUBLIC
            or linked.event_type == ACTION or tx.receipt(command.campaign_id, source) is None
        ):
            raise ContractError(ErrorCode.INVALID_COMMAND, "public mechanical receipt unavailable")
        if any(event.event_type == ACTION and event.causation_id == linked.event_id for event in history):
            raise ContractError(ErrorCode.ACTION_CONFLICT, "narrative update already recorded")
        event = EventEnvelope(
            schema_version=1, event_id=uuid4().hex, campaign_id=command.campaign_id,
            sequence=command.expected_revision + 1, causation_id=linked.event_id,
            actor_id=command.actor_id, rules_version=VERSION, in_world_time=history[-1].in_world_time,
            visibility=Visibility.PUBLIC, receipt_id=None, event_type=ACTION,
            rules_source=VERSION, payload={"text": text, "source_receipt": source},
        )
        result = {"status": "committed", "event_id": event.event_id, "revision": event.sequence}
        tx.commit_event_result(command, event, result)
        return result
