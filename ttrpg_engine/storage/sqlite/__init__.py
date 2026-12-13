"""Trusted SQLite storage for command reservations and committed outcomes."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from ttrpg_engine.contracts import (
    Command,
    ContractError,
    ErrorCode,
    IDENTIFIER,
    CompletedCommand,
    MechanicalKind,
    classify_mechanical_event,
)
from ttrpg_engine.events import EventEnvelope

SCHEMA_VERSION = 3
_APPLICATION_ID = 0x54545250
_GRANT_SCHEMA = """CREATE TABLE action_grants (
    campaign TEXT NOT NULL REFERENCES campaigns(id),
    action TEXT NOT NULL,
    intent TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (campaign, action),
    UNIQUE (campaign, intent)
)"""

_EVENT_SCHEMA = """CREATE TABLE events (
        campaign TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        event TEXT NOT NULL UNIQUE,
        cause TEXT,
        receipt TEXT,
        request TEXT NOT NULL,
        world_time INTEGER NOT NULL CHECK (world_time >= 0),
        envelope_json TEXT NOT NULL,
        PRIMARY KEY (campaign, sequence),
        UNIQUE (campaign, event),
        UNIQUE (campaign, request),
        UNIQUE (campaign, receipt),
        FOREIGN KEY (campaign, request) REFERENCES intents(campaign, request),
        FOREIGN KEY (campaign, cause) REFERENCES events(campaign, event),
        FOREIGN KEY (campaign, receipt, request)
            REFERENCES roll_receipts(campaign, receipt, request)
    )"""

_SCHEMA = (
    """CREATE TABLE campaigns (
        id TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
    )""",
    """CREATE TABLE intents (
        campaign TEXT NOT NULL REFERENCES campaigns(id),
        request TEXT NOT NULL,
        intent TEXT NOT NULL,
        action TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        command_json TEXT NOT NULL,
        PRIMARY KEY (campaign, request),
        UNIQUE (campaign, intent),
        UNIQUE (campaign, action)
    )""",
    """CREATE TABLE roll_receipts (
        campaign TEXT NOT NULL,
        receipt TEXT NOT NULL,
        request TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (campaign, receipt),
        UNIQUE (campaign, request),
        UNIQUE (campaign, receipt, request),
        FOREIGN KEY (campaign, request) REFERENCES intents(campaign, request)
    )""",
    _EVENT_SCHEMA,
    """CREATE TABLE command_results (
        campaign TEXT NOT NULL,
        request TEXT NOT NULL,
        result_json TEXT NOT NULL,
        PRIMARY KEY (campaign, request),
        FOREIGN KEY (campaign, request) REFERENCES events(campaign, request)
    )""",
)


class StorageError(RuntimeError):
    """Unsupported database or inconsistent trusted storage input."""


def _encode(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _decode(raw: str) -> dict[str, Any]:
    return json.loads(raw)


def _create_private_file(path: Path) -> None:
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))


def _migrate_v2_to_v3(db: sqlite3.Connection) -> None:
    """Replace events in place, keeping dependent tables and their SQL intact."""
    objects = db.execute(
        """SELECT sql FROM sqlite_master WHERE tbl_name = 'events'
           AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY rowid"""
    ).fetchall()
    db.execute(_EVENT_SCHEMA.replace("CREATE TABLE events (", "CREATE TABLE events_v3 ("))
    db.execute("""INSERT INTO events_v3
                  SELECT campaign, sequence, event, cause, receipt, request, world_time, envelope_json
                  FROM events""")
    db.execute("DROP TABLE events")
    # Preserve references to the original name in other triggers and views.
    # Modern ALTER otherwise reparses them while the original table is absent.
    db.execute("PRAGMA legacy_alter_table = ON")
    db.execute("ALTER TABLE events_v3 RENAME TO events")
    db.execute("PRAGMA legacy_alter_table = OFF")
    for (statement,) in objects:
        db.execute(statement)


def _install_append_only_triggers(db: sqlite3.Connection) -> None:
    for table in ("intents", "roll_receipts", "events", "command_results"):
        for operation in ("update", "delete"):
            db.execute(f"""CREATE TRIGGER {table}_append_only_{operation}
                           BEFORE {operation} ON {table}
                           BEGIN SELECT RAISE(ABORT, 'committed command history is append-only'); END""")


class SQLiteRepository:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        try:
            _create_private_file(self.path)
        except FileExistsError:
            pass
        with self._connect() as db, db:
            # Only this short-lived DDL connection may replace a referenced table.
            # SQLite ignores foreign_keys changes inside a transaction.
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            application = db.execute("PRAGMA application_id").fetchone()[0]
            if version == 0 and application == 0:
                self._initialize(db)
            elif version in (1, 2) and application == _APPLICATION_ID:
                if version == 1:
                    db.execute(_GRANT_SCHEMA)
                _migrate_v2_to_v3(db)
                _install_append_only_triggers(db)
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise StorageError("SQLite migration failed foreign key check")
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION or application != _APPLICATION_ID:
                raise StorageError("unsupported SQLite schema version")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            # REPLACE must fire append-only DELETE triggers on conflicting rows.
            db.execute("PRAGMA recursive_triggers = ON")
            yield db

    @staticmethod
    def _initialize(db: sqlite3.Connection) -> None:
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )}
        if tables:
            legacy = {row[1] for row in db.execute("PRAGMA table_info(receipts)")}
            if tables != {"receipts"} or legacy != {"campaign", "request_id", "receipt_id", "request", "result"}:
                raise StorageError("unrecognized unversioned SQLite database")
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute(_GRANT_SCHEMA)
        _install_append_only_triggers(db)
        db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def get_idempotency_record(self, campaign_id: str, request_id: str) -> dict[str, Any] | None:
        """Repository lookup used by authenticated command-status endpoints."""
        with self.transaction() as tx:
            completed = tx.completed_command(campaign_id, request_id)
        return completed["result"] if completed is not None else None

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        """Hold the write lock across reservation, resolution, and persistence."""
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield Transaction(db)

    def backup(self, destination: str | Path) -> None:
        """Write a consistent copy to a new file, which can be opened as a repository."""
        target = Path(destination)
        _create_private_file(target)
        try:
            with self._connect() as source, closing(sqlite3.connect(target)) as copy:
                source.backup(copy)
        except BaseException:
            target.unlink()
            raise


def _validate_outcome(
    command: Command, event: EventEnvelope, receipt: Mapping[str, Any] | None,
    result: Mapping[str, Any],
) -> None:
    """Shared by both adapters after checking the immutable reservation."""
    if (event.campaign_id != command.campaign_id or event.actor_id != command.actor_id
            or event.rules_version != command.rules_version or event.visibility != command.visibility
            or event.sequence != command.expected_revision + 1):
        raise StorageError("event does not match the reserved command")
    if event.payload.get("action_id", command.action_id) != command.action_id:
        raise StorageError("event does not match the reserved action")
    if (command.action in ("encounter.act", "encounter.use_ready")
            and command.parameters.get("action") != event.payload.get("action")):
        raise StorageError("event does not match the reserved encounter action")
    if event.causation_id == event.event_id:
        raise StorageError("an event cannot cause itself")
    kind = classify_mechanical_event(command.action, event.event_type, event.payload)
    if kind is MechanicalKind.UNKNOWN:
        raise StorageError("unsupported command and event pairing")
    if receipt is None:
        if kind is not MechanicalKind.DETERMINISTIC or event.receipt_id is not None:
            raise StorageError("only deterministic events may commit without a receipt")
        if (result.get("status") != "committed" or result.get("receipt_ids")
                or type(result.get("revision", event.sequence)) is not int
                or result.get("revision", event.sequence) != event.sequence):
            raise StorageError("invalid deterministic result")
    elif event.receipt_id is None:
        raise StorageError("receipt-bound event requires a receipt")
    if (result.get("receipt_id", event.receipt_id) != event.receipt_id
            or result.get("event_id", event.event_id) != event.event_id):
        raise StorageError("result does not match the event")


def _validate_receipt(
    command: Command, event: EventEnvelope, receipt: Mapping[str, Any],
) -> None:
    """Check trusted handler evidence before releasing the outcome savepoint."""
    if not receipt:
        raise StorageError("empty receipt cannot substantiate an outcome")
    if classify_mechanical_event(command.action, event.event_type, event.payload) is not MechanicalKind.RANDOM:
        return
    if command.action == "encounter.start":
        rolls = receipt.get("initiative")
        if (isinstance(rolls, Mapping) and rolls and isinstance(event.payload.get("initiative"), Mapping)
                and rolls.keys() == event.payload["initiative"].keys()
                and all(isinstance(roll, Mapping) and roll.get("group_results")
                        and roll.get("total") == event.payload["initiative"][actor]
                        for actor, roll in rolls.items())):
            return
    elif (command.action == "pf2e.cast-spell" and event.payload.get("disrupted") is True
          and receipt == {"check": None, "damage_roll": None}):
        # The casting handler records disruption before any dice are drawn.
        return
    elif command.action == "pf2e.check" and "grant" not in command.parameters and receipt.keys() == {"die"}:
        # Preserve the original adapter's compact d20 outcome.
        if type(receipt["die"]) is int and 1 <= receipt["die"] <= 20:
            return
    else:
        check = receipt.get("attack" if command.action.startswith("combat.") else "check")
        if isinstance(check, Mapping):
            draws = check.get("raw_draws")
            if (isinstance(draws, (list, tuple)) and draws
                    and all(type(die) is int and 1 <= die <= 20 for die in draws)
                    and type(check.get("selected_die")) is int and check["selected_die"] in draws
                    and check.get("generator_kind") and check.get("rules_version") == command.rules_version
                    and check.get("final_degree") and type(check.get("total")) is int):
                return
    raise StorageError("random outcome requires matching roll evidence")


def _runtime_grant_conflicts(
    command: Command, payload: Mapping[str, Any], grants: list[dict[str, Any]],
) -> None:
    """Run under the campaign write lock; legacy-only grants retain old semantics."""
    runtime = "runtime_issuer" in payload
    for grant in grants:
        if not runtime and "runtime_issuer" not in grant:
            continue
        declared = grant.get("command")
        if not isinstance(declared, dict):
            raise StorageError("invalid stored grant")
        if declared.get("request_id") == command.request_id:
            raise ContractError(ErrorCode.REQUEST_CONFLICT, "grant request already exists")
        if declared.get("expected_revision") == command.expected_revision:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "outstanding grant already exists")


def _current_runtime_grant(
    revision: int, grants: list[dict[str, Any]],
) -> dict[str, Any] | None:
    current = [g for g in grants if "runtime_issuer" in g
               and g["command"]["expected_revision"] == revision]
    if len(current) > 1:
        raise StorageError("ambiguous runtime grants")
    return current[0] if current else None


def _validate_runtime_budget(
    command: Command, payload: Mapping[str, Any], events: tuple[EventEnvelope, ...],
) -> None:
    slot = payload["slot"]
    spent = sum(e.payload["action_cost"] for e in events
                if e.actor_id == command.actor_id and e.event_type == "check.resolved")
    if spent + slot["cost"] > slot["action_budget"]:
        raise ContractError(ErrorCode.ACTION_CONFLICT, "action budget exhausted")


class Transaction:
    """One trusted transaction. The repository closes it on context exit."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def action_grant(self, campaign: str, action: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT payload_json FROM action_grants WHERE campaign = ? AND action = ?", (campaign, action),
        ).fetchone()
        return _decode(row[0]) if row is not None else None

    def _action_grants(self, campaign: str) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT payload_json FROM action_grants WHERE campaign = ?", (campaign,),
        )
        return [_decode(row[0]) for row in rows]

    def current_runtime_grant(self, campaign: str) -> dict[str, Any] | None:
        return _current_runtime_grant(self.campaign_revision(campaign), self._action_grants(campaign))

    def save_action_grant(self, command: Command, payload: Mapping[str, Any]) -> None:
        encoded = _encode(payload)
        campaign = command.campaign_id
        existing = self.action_grant(campaign, command.action_id)
        if existing is not None and _encode(existing) == encoded:
            return
        if self.campaign_revision(campaign) != command.expected_revision:
            raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
        _runtime_grant_conflicts(command, payload, self._action_grants(campaign))
        if "runtime_issuer" in payload:
            if self._db.execute(
                "SELECT 1 FROM intents WHERE campaign = ? AND (request = ? OR intent = ? OR action = ?)",
                (campaign, command.request_id, command.intent_id, command.action_id),
            ).fetchone():
                raise ContractError(ErrorCode.ACTION_CONFLICT, "command identity already reserved")
            _validate_runtime_budget(command, payload, self.events(campaign))
        changed = self._db.execute(
            "INSERT INTO action_grants VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (campaign, command.action_id, command.intent_id, encoded),
        )
        if changed.rowcount != 1:
            raise ContractError(ErrorCode.ACTION_CONFLICT, "grant action or intent already exists")

    def create_campaign(self, campaign_id: str) -> None:
        if not isinstance(campaign_id, str) or not IDENTIFIER.fullmatch(campaign_id):
            raise StorageError("invalid campaign ID")
        self._db.execute("INSERT INTO campaigns (id) VALUES (?)", (campaign_id,))

    def campaign_revision(self, campaign_id: str) -> int:
        row = self._db.execute("SELECT revision FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise StorageError("campaign does not exist")
        return int(row[0])

    def reserve(self, command: Command) -> dict[str, Any] | None:
        """Return a cached outcome for an exact retry or reserve a command slot."""
        key = (command.campaign_id, command.request_id)
        previous = self._db.execute(
            """SELECT i.payload_hash, r.result_json FROM intents AS i
               LEFT JOIN command_results AS r USING (campaign, request)
               WHERE i.campaign = ? AND i.request = ?""", key,
        ).fetchone()
        payload_hash = command.payload_hash()
        if previous and previous[0] != payload_hash:
            raise ContractError(ErrorCode.REQUEST_CONFLICT, "request payload changed")
        if previous and previous[1] is not None:
            return _decode(previous[1])

        if self.campaign_revision(command.campaign_id) != command.expected_revision:
            raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
        if not previous:
            conflict = self._db.execute(
                "SELECT 1 FROM intents WHERE campaign = ? AND (intent = ? OR action = ?)",
                (command.campaign_id, command.intent_id, command.action_id),
            ).fetchone()
            if conflict:
                raise ContractError(ErrorCode.ACTION_CONFLICT, "action or intent already reserved")
            self._db.execute("INSERT INTO intents VALUES (?, ?, ?, ?, ?, ?)", (
                *key, command.intent_id, command.action_id, payload_hash, command.to_json(),
            ))
        return None

    def completed_command(self, campaign_id: str, request_id: str) -> CompletedCommand | None:
        """Return the canonical completed command and cached result, campaign-scoped."""
        row = self._db.execute(
            """SELECT i.command_json, r.result_json
               FROM intents AS i
               JOIN command_results AS r USING (campaign, request)
               WHERE i.campaign = ? AND i.request = ?""",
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
            "SELECT payload_hash FROM intents WHERE campaign = ? AND request = ?", key,
        ).fetchone()
        if reservation is None or reservation[0] != command.payload_hash():
            raise StorageError("outcome requires the exact reserved command")
        _validate_outcome(command, event, receipt, result)
        previous_time = self._db.execute(
            "SELECT world_time FROM events WHERE campaign = ? AND sequence = ?",
            (command.campaign_id, command.expected_revision),
        ).fetchone()
        if previous_time and event.in_world_time < previous_time[0]:
            raise StorageError("in-world time must not move backwards")
        result_json = _encode(result)
        event_json = event.canonical_json()
        self._db.execute("SAVEPOINT outcome")
        try:
            changed = self._db.execute(
                "UPDATE campaigns SET revision = ? WHERE id = ? AND revision = ?",
                (event.sequence, command.campaign_id, command.expected_revision),
            )
            if changed.rowcount != 1:
                raise ContractError(ErrorCode.STALE_REVISION, "campaign revision changed")
            if receipt is not None:
                self._db.execute("INSERT INTO roll_receipts VALUES (?, ?, ?, ?)", (
                    command.campaign_id, event.receipt_id, command.request_id, _encode(receipt),
                ))
            self._db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                event.campaign_id, event.sequence, event.event_id, event.causation_id,
                event.receipt_id, command.request_id, event.in_world_time, event_json,
            ))
            if receipt is not None:
                _validate_receipt(command, event, receipt)
            self._db.execute("INSERT INTO command_results VALUES (?, ?, ?)", (*key, result_json))
        except BaseException:
            self._db.execute("ROLLBACK TO outcome")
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
            "SELECT envelope_json FROM events WHERE campaign = ? ORDER BY sequence", (campaign_id,),
        )
        return tuple(EventEnvelope(**_decode(raw)) for (raw,) in rows)

    def receipt(self, campaign_id: str, receipt_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT payload_json FROM roll_receipts WHERE campaign = ? AND receipt = ?",
            (campaign_id, receipt_id),
        ).fetchone()
        return _decode(row[0]) if row else None
