"""Synthetic process exits for disposable PostgreSQL runtime recovery."""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import psycopg

from ttrpg_engine.commands import ActorAccess, CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Command, Role
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.postgres import PostgresRepository, Transaction
from ttrpg_engine.storage.sqlite import StorageError
from tests.concurrency.interruption import ExitAfterStatement


CAMPAIGN = "synthetic-runtime-postgres-recovery"
GM = ActorAccess(CAMPAIGN, "runtime-gm", Role.TRUSTED_GM)
PLAYER = ActorAccess(CAMPAIGN, "runtime-player", Role.PLAYER)
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"


def declared_command(revision: int = 0) -> Command:
    return Command.from_mapping({
        "schema_version": 1,
        "campaign_id": CAMPAIGN,
        "request_id": "postgres-recovery-request",
        "intent_id": "postgres-recovery-intent",
        "action_id": "postgres-recovery-action",
        "expected_revision": revision,
        "action": "pf2e.check",
        "actor_id": "runtime-scout",
        "target_id": "crossing",
        "rules_version": PF2E_REMASTER_RULES_VERSION,
        "visibility": "public",
        "parameters": {},
    })


dsn, schema, mode = sys.argv[1:]
options = psycopg.conninfo.conninfo_to_dict(dsn)


def connect():
    return psycopg.connect(**options)


repository = PostgresRepository(connect, schema=schema)
try:
    with repository.transaction() as tx:
        tx.campaign_revision(CAMPAIGN)
except StorageError:
    with repository.transaction() as tx:
        try:
            tx.create_campaign(CAMPAIGN)
        except psycopg.errors.UniqueViolation:
            pass

grants = DurableCheckGrants(repository)
policy = RuntimeCheckPolicy(
    "runtime-player",
    frozenset({"crossing"}),
    frozenset({4}),
    1,
)
declared = declared_command()


def issue():
    grants.issue_runtime(declared, policy, GM, dc=15, modifier=4, cost=1)


if mode == "grant_before_reservation":
    def exit_before(self, *args):
        os._exit(100)

    with patch.object(Transaction, "save_action_grant", exit_before):
        issue()
elif mode == "grant_during_persistence":
    original_grant_save = Transaction.save_action_grant

    def exit_during(self, *args):
        original_grant_save(self, *args)
        os._exit(101)

    with patch.object(Transaction, "save_action_grant", exit_during):
        issue()
elif mode == "grant_after_commit":
    issue()
    os._exit(102)
elif mode == "resolution_before_reservation":
    issue()

    def exit_before(self, *args):
        os._exit(103)

    with patch.object(Transaction, "reserve", exit_before):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_after_reservation":
    issue()
    original_reserve = Transaction.reserve

    def exit_after(self, *args):
        original_reserve(self, *args)
        os._exit(104)

    with patch.object(Transaction, "reserve", exit_after):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_after_rng":
    issue()
    resolve = __import__("ttrpg_engine.commands", fromlist=["resolve_pf2e_check"]).resolve_pf2e_check

    def exit_after_rng(*args, **kwargs):
        resolved = resolve(*args, **kwargs)
        os._exit(105)
        return resolved

    with patch("ttrpg_engine.commands.resolve_pf2e_check", exit_after_rng):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_during_persistence":
    issue()
    original_commit = Transaction.commit_outcome

    def exit_during_commit(self, *args):
        original_commit(self, *args)
        os._exit(106)

    with patch.object(Transaction, "commit_outcome", exit_during_commit):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_mid_persistence":
    issue()
    original_commit = Transaction.commit_outcome

    def exit_after_receipt_write(self, *args):
        self._db = ExitAfterStatement(
            self._db, "INSERT INTO ttrpg_roll_receipts", 108,
        )
        original_commit(self, *args)

    with patch.object(Transaction, "commit_outcome", exit_after_receipt_write):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_after_commit":
    issue()
    with patch(RANDOM, return_value=8):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
    os._exit(107)
elif mode in {"resolve_concurrently", "replay_concurrently"}:
    if grants.lookup(declared) is None:
        raise RuntimeError("concurrent recovery requires a committed grant")
    print("READY", flush=True)
    if sys.stdin.readline().strip() != "GO":
        raise RuntimeError("resolution barrier was not released")
    with patch(RANDOM, return_value=8) as draw:
        result = check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
    with repository.transaction() as tx:
        events = tx.events(CAMPAIGN)
    views = CampaignViews(
        ViewAccess(CAMPAIGN, Role.PLAYER), events, public_id_key=bytes(range(32)),
    )
    public_events = views.public_events()["events"]
    print(json.dumps({
        "result": result,
        "rng_calls": draw.call_count,
        "public_receipt_id": public_events[0]["receipt"],
    }, sort_keys=True))
else:
    raise ValueError("unknown PostgreSQL runtime recovery mode")
