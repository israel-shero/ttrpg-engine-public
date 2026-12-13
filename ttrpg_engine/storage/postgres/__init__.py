"""PostgreSQL command storage using a supplied, non-autocommit connection."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from typing import Any, Protocol

from ttrpg_engine.contracts import (
    Command,
    ContractError,
    ErrorCode,
    IDENTIFIER,
    CompletedCommand,
)
from ttrpg_engine.events import EventEnvelope
from ttrpg_engine.storage.sqlite import (
    StorageError, _current_runtime_grant, _runtime_grant_conflicts, _validate_outcome,
    _validate_receipt, _validate_runtime_budget,
)

SCHEMA_VERSION = 4
_MIGRATION_LOCK_NAMESPACE = 0x54545250
_GRANT_SCHEMA = """CREATE TABLE ttrpg_action_grants (
    campaign TEXT NOT NULL REFERENCES ttrpg_campaigns(id),
    action TEXT NOT NULL,
    intent TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (campaign, action),
    UNIQUE (campaign, intent)
)"""
_SCHEMA_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")

_SCHEMA = (
    """CREATE TABLE ttrpg_campaigns (
        id TEXT PRIMARY KEY NOT NULL,
        revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0)
    )""",
    """CREATE TABLE ttrpg_intents (
        campaign TEXT NOT NULL REFERENCES ttrpg_campaigns(id),
        request TEXT NOT NULL,
        intent TEXT NOT NULL,
        action TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        command_json TEXT NOT NULL,
        PRIMARY KEY (campaign, request),
        UNIQUE (campaign, intent),
        UNIQUE (campaign, action)
    )""",
    """CREATE TABLE ttrpg_roll_receipts (
        campaign TEXT NOT NULL,
        receipt TEXT NOT NULL,
        request TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (campaign, receipt),
        UNIQUE (campaign, request),
        UNIQUE (campaign, receipt, request),
        FOREIGN KEY (campaign, request) REFERENCES ttrpg_intents(campaign, request)
    )""",
    """CREATE TABLE ttrpg_events (
        campaign TEXT NOT NULL,
        sequence BIGINT NOT NULL CHECK (sequence > 0),
        event TEXT NOT NULL UNIQUE,
        cause TEXT,
        receipt TEXT NOT NULL,
        request TEXT NOT NULL,
        world_time BIGINT NOT NULL CHECK (world_time >= 0),
        envelope_json TEXT NOT NULL,
        PRIMARY KEY (campaign, sequence),
        UNIQUE (campaign, event),
        UNIQUE (campaign, request),
        UNIQUE (campaign, receipt),
        FOREIGN KEY (campaign, cause) REFERENCES ttrpg_events(campaign, event),
        FOREIGN KEY (campaign, receipt, request)
            REFERENCES ttrpg_roll_receipts(campaign, receipt, request)
    )""",
    """CREATE TABLE ttrpg_command_results (
        campaign TEXT NOT NULL,
        request TEXT NOT NULL,
        result_json TEXT NOT NULL,
        PRIMARY KEY (campaign, request),
        FOREIGN KEY (campaign, request) REFERENCES ttrpg_events(campaign, request)
    )""",
)


class Cursor(Protocol):
    @property
    def rowcount(self) -> int: ...
    def fetchone(self) -> tuple[Any, ...] | None: ...
    def __iter__(self) -> Iterator[tuple[Any, ...]]: ...


class Connection(Protocol):
    @property
    def autocommit(self) -> bool: ...
    def execute(self, query: str, params: Sequence[Any] = ()) -> Cursor: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


def _encode(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _decode(raw: str) -> dict[str, Any]:
    return json.loads(raw)


def _migrate_v3_to_v4(db: Connection) -> None:
    """Apply the nullable-event-receipt upgrade and version marker atomically."""
    db.execute("ALTER TABLE ttrpg_events ALTER COLUMN receipt DROP NOT NULL")
    db.execute("""ALTER TABLE ttrpg_events ADD FOREIGN KEY (campaign, request)
                  REFERENCES ttrpg_intents(campaign, request)""")
    db.execute("UPDATE ttrpg_schema_version SET version = %s WHERE singleton", (SCHEMA_VERSION,))


def _protect_history(db: Connection) -> None:
    db.execute("""CREATE FUNCTION ttrpg_reject_history_mutation() RETURNS trigger
                  LANGUAGE plpgsql AS $$
                  BEGIN
                      RAISE EXCEPTION 'committed command history is append-only';
                  END;
                  $$""")
    for table in ("ttrpg_intents", "ttrpg_roll_receipts", "ttrpg_events", "ttrpg_command_results"):
        db.execute(f"""CREATE TRIGGER ttrpg_append_only
                       BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
                       FOR EACH STATEMENT EXECUTE FUNCTION ttrpg_reject_history_mutation()""")


class PostgresRepository:
    def __init__(
        self, connect: Callable[[], Connection], *, schema: str = "public", migrate: bool = True,
    ) -> None:
        if not _SCHEMA_NAME.fullmatch(schema):
            raise StorageError("invalid PostgreSQL schema name")
        self._factory = connect
        self._schema = schema
        with self._connect() as db:
            if not migrate:
                self._require_current_schema(db)
                return
            db.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
                       (_MIGRATION_LOCK_NAMESPACE, schema))
            exists = db.execute("SELECT to_regclass('ttrpg_schema_version')").fetchone()
            if exists and exists[0] is not None:
                row = db.execute("SELECT version FROM ttrpg_schema_version WHERE singleton").fetchone()
                if row is None or row[0] not in (1, 2, 3, SCHEMA_VERSION):
                    raise StorageError("unsupported PostgreSQL schema version")
                version = row[0]
            else:
                db.execute("""CREATE TABLE ttrpg_schema_version (
                    singleton BOOLEAN PRIMARY KEY CHECK (singleton),
                    version INTEGER NOT NULL CHECK (version > 0)
                )""")
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute("INSERT INTO ttrpg_schema_version VALUES (TRUE, 1)")
                version = 1
            if version == 1:
                _protect_history(db)
            if version < 3:
                db.execute(_GRANT_SCHEMA)
            if version < SCHEMA_VERSION:
                _migrate_v3_to_v4(db)

    @staticmethod
    def _require_current_schema(db: Connection) -> None:
        exists = db.execute("SELECT to_regclass('ttrpg_schema_version')").fetchone()
        if exists is None or exists[0] is None:
            raise StorageError("PostgreSQL schema must be migrated before startup")
        row = db.execute("SELECT version FROM ttrpg_schema_version WHERE singleton").fetchone()
        if row != (SCHEMA_VERSION,):
            raise StorageError("PostgreSQL schema must be migrated before startup")

    @contextmanager
    def _connect(self) -> Iterator[Connection]:
        with closing(self._factory()) as db:
            if db.autocommit:
                raise StorageError("PostgreSQL connections must use transactions")
            try:
                db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                db.execute(f'SET LOCAL search_path TO "{self._schema}"')
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def get_idempotency_record(self, campaign_id: str, request_id: str) -> dict[str, Any] | None:
        """Repository lookup used by authenticated command-status endpoints."""
        with self.transaction() as tx:
            completed = tx.completed_command(campaign_id, request_id)
        return completed["result"] if completed is not None else None

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        with self._connect() as db:
            yield Transaction(db)


class Transaction:
    """One trusted transaction. The repository closes it on context exit."""

    def __init__(self, db: Connection):
        self._db = db

    def action_grant(self, campaign: str, action: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT payload_json FROM ttrpg_action_grants WHERE campaign = %s AND action = %s",
            (campaign, action),
        ).fetchone()
        return _decode(row[0]) if row is not None else None

    def _action_grants(self, campaign: str) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT payload_json FROM ttrpg_action_grants WHERE campaign = %s", (campaign,),
        )
        return [_decode(row[0]) for row in rows]

    def current_runtime_grant(self, campaign: str) -> dict[str, Any] | None:
        locked = self._db.execute(
            "SELECT revision FROM ttrpg_campaigns WHERE id = %s FOR UPDATE", (campaign,),
        ).fetchone()
        if locked is None:
            raise StorageError("campaign does not exist")
        return _current_runtime_grant(int(locked[0]), self._action_grants(campaign))

    def save_action_grant(self, command: Command, payload: Mapping[str, Any]) -> None:
        encoded = _encode(payload)
        campaign = command.campaign_id
        locked = self._db.execute(
            "SELECT revision FROM ttrpg_campaigns WHERE id = %s FOR UPDATE", (campaign,),
        ).fetchone()
        if locked is None:
            raise StorageError("campaign does not exist")
        existing = self.action_grant(campaign, command.action_id)
        if existing is not None and _encode(existing) == encoded:
            return
        if locked[0] != command.expected_revision:
            raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
        _runtime_grant_conflicts(command, payload, self._action_grants(campaign))
        if "runtime_issuer" in payload:
            if self._db.execute(
                "SELECT 1 FROM ttrpg_intents WHERE campaign = %s AND (request = %s OR intent = %s OR action = %s)",
                (campaign, command.request_id, command.intent_id, command.action_id),
            ).fetchone():
                raise ContractError(ErrorCode.ACTION_CONFLICT, "command identity already reserved")
            _validate_runtime_budget(command, payload, self.events(campaign))
        changed = self._db.execute(
            "INSERT INTO ttrpg_action_grants VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (campaign, command.action_id, command.intent_id, encoded),
        )
        if changed.rowcount != 1:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "grant action or intent already exists")

    def create_campaign(self, campaign_id: str) -> None:
        if not isinstance(campaign_id, str) or not IDENTIFIER.fullmatch(campaign_id):
            raise StorageError("invalid campaign ID")
        self._db.execute("INSERT INTO ttrpg_campaigns (id) VALUES (%s)", (campaign_id,))

    def campaign_revision(self, campaign_id: str) -> int:
        row = self._db.execute("SELECT revision FROM ttrpg_campaigns WHERE id = %s", (campaign_id,)).fetchone()
        if row is None:
            raise StorageError("campaign does not exist")
        return int(row[0])

    def reserve(self, command: Command) -> dict[str, Any] | None:
        """Return a cached outcome for an exact retry or reserve a command slot."""
        locked = self._db.execute(
            "SELECT revision FROM ttrpg_campaigns WHERE id = %s FOR UPDATE",
            (command.campaign_id,),
        ).fetchone()
        if locked is None:
            raise StorageError("campaign does not exist")
        key = (command.campaign_id, command.request_id)
        previous = self._db.execute(
            """SELECT i.payload_hash, r.result_json FROM ttrpg_intents AS i
               LEFT JOIN ttrpg_command_results AS r USING (campaign, request)
               WHERE i.campaign = %s AND i.request = %s""", key,
        ).fetchone()
        payload_hash = command.payload_hash()
        if previous and previous[0] != payload_hash:
            raise ContractError(ErrorCode.REQUEST_CONFLICT, "request payload changed")
        if previous and previous[1] is not None:
            return _decode(previous[1])

        if locked[0] != command.expected_revision:
            raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
        if not previous:
            conflict = self._db.execute(
                "SELECT 1 FROM ttrpg_intents WHERE campaign = %s AND (intent = %s OR action = %s)",
                (command.campaign_id, command.intent_id, command.action_id),
            ).fetchone()
            if conflict:
                raise ContractError(ErrorCode.ACTION_CONFLICT, "action or intent already reserved")
            self._db.execute("INSERT INTO ttrpg_intents VALUES (%s, %s, %s, %s, %s, %s)", (
                *key, command.intent_id, command.action_id, payload_hash, command.to_json(),
            ))
        return None

    def completed_command(self, campaign_id: str, request_id: str) -> CompletedCommand | None:
        """Return the canonical completed command and cached result, campaign-scoped."""
        row = self._db.execute(
            """SELECT i.command_json, r.result_json
               FROM ttrpg_intents AS i
               JOIN ttrpg_command_results AS r USING (campaign, request)
               WHERE i.campaign = %s AND i.request = %s""",
            (campaign_id, request_id),
        ).fetchone()
        if row is None:
            return None
        return {"command": _decode(row[0]), "result": _decode(row[1])}

    def _commit_atomic(
        self, command: Command, event: EventEnvelope,
        receipt: Mapping[str, Any] | None, result: Mapping[str, Any],
    ) -> None:
        key = (command.campaign_id, command.request_id)
        reservation = self._db.execute(
            "SELECT payload_hash FROM ttrpg_intents WHERE campaign = %s AND request = %s", key,
        ).fetchone()
        if reservation is None or reservation[0] != command.payload_hash():
            raise StorageError("outcome requires the exact reserved command")
        _validate_outcome(command, event, receipt, result)
        previous_time = self._db.execute(
            "SELECT world_time FROM ttrpg_events WHERE campaign = %s AND sequence = %s",
            (command.campaign_id, command.expected_revision),
        ).fetchone()
        if previous_time and event.in_world_time < previous_time[0]:
            raise StorageError("in-world time must not move backwards")
        result_json = _encode(result)
        event_json = event.canonical_json()
        self._db.execute("SAVEPOINT outcome")
        try:
            changed = self._db.execute(
                "UPDATE ttrpg_campaigns SET revision = %s WHERE id = %s AND revision = %s",
                (event.sequence, command.campaign_id, command.expected_revision),
            )
            if changed.rowcount != 1:
                raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
            if receipt is not None:
                self._db.execute("INSERT INTO ttrpg_roll_receipts VALUES (%s, %s, %s, %s)", (
                    command.campaign_id, event.receipt_id, command.request_id, _encode(receipt),
                ))
            self._db.execute("INSERT INTO ttrpg_events VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (
                event.campaign_id, event.sequence, event.event_id, event.causation_id,
                event.receipt_id, command.request_id, event.in_world_time, event_json,
            ))
            if receipt is not None:
                _validate_receipt(command, event, receipt)
            self._db.execute("INSERT INTO ttrpg_command_results VALUES (%s, %s, %s)", (*key, result_json))
        except BaseException:
            self._db.execute("ROLLBACK TO SAVEPOINT outcome")
            raise
        finally:
            self._db.execute("RELEASE outcome")

    def commit_outcome(
        self, command: Command, event: EventEnvelope, receipt: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        """Persist one receipt-bound event and its cached result as one revision."""
        if not isinstance(receipt, Mapping):
            raise StorageError("receipt-bound commit requires a receipt")
        self._commit_atomic(command, event, receipt, result)

    def commit_event_result(
        self, command: Command, event: EventEnvelope, result: Mapping[str, Any],
    ) -> None:
        """Persist a receipt-free deterministic event and cached result atomically."""
        self._commit_atomic(command, event, None, result)

    def events(self, campaign_id: str) -> tuple[EventEnvelope, ...]:
        rows = self._db.execute(
            "SELECT envelope_json FROM ttrpg_events WHERE campaign = %s ORDER BY sequence", (campaign_id,),
        )
        return tuple(EventEnvelope(**_decode(raw)) for (raw,) in rows)

    def receipt(self, campaign_id: str, receipt_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT payload_json FROM ttrpg_roll_receipts WHERE campaign = %s AND receipt = %s",
            (campaign_id, receipt_id),
        ).fetchone()
        return _decode(row[0]) if row else None
