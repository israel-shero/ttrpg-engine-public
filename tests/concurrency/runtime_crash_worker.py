"""Synthetic process exits for runtime GM grant and resolution recovery."""

from __future__ import annotations

import os
import sqlite3
import sys
from unittest.mock import patch

from ttrpg_engine.commands import ActorAccess, CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Command, Role
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError, Transaction

from tests.concurrency.interruption import ExitAfterStatement


CAMPAIGN = "synthetic-runtime-recovery"
GM = ActorAccess(CAMPAIGN, "runtime-gm", Role.TRUSTED_GM)
PLAYER = ActorAccess(CAMPAIGN, "runtime-player", Role.PLAYER)
RANDOM = "ttrpg_engine.randomness.dice.secrets.randbelow"


def command(request: str = "recovery-request", revision: int = 0) -> Command:
    return Command.from_mapping({
        "schema_version": 1,
        "campaign_id": CAMPAIGN,
        "request_id": request,
        "intent_id": "runtime-recovery-intent",
        "action_id": "runtime-recovery-action",
        "expected_revision": revision,
        "action": "pf2e.check",
        "actor_id": "runtime-scout",
        "target_id": "crossing",
        "rules_version": PF2E_REMASTER_RULES_VERSION,
        "visibility": "public",
        "parameters": {},
    })


def setup(repository: SQLiteRepository) -> tuple[DurableCheckGrants, RuntimeCheckPolicy, Command]:
    try:
        with repository.transaction() as tx:
            tx.campaign_revision(CAMPAIGN)
    except StorageError:
        try:
            with repository.transaction() as tx:
                tx.create_campaign(CAMPAIGN)
        except sqlite3.IntegrityError:
            with repository.transaction() as tx:
                tx.campaign_revision(CAMPAIGN)
    grants = DurableCheckGrants(repository)
    policy = RuntimeCheckPolicy(
        "runtime-player",
        frozenset({"crossing"}),
        frozenset({4}),
        1,
    )
    return grants, policy, command()


path, mode = sys.argv[1:]
repository = SQLiteRepository(path)
grants, policy, declared = setup(repository)


def issue():
    grants.issue_runtime(declared, policy, GM, dc=15, modifier=4, cost=1)


if mode == "grant_before_reservation":
    def exit_before(self, *args):
        os._exit(90)

    with patch.object(Transaction, "save_action_grant", exit_before):
        issue()
elif mode == "grant_during_persistence":
    original_grant_save = Transaction.save_action_grant

    def exit_during(self, *args):
        original_grant_save(self, *args)
        os._exit(91)

    with patch.object(Transaction, "save_action_grant", exit_during):
        issue()
elif mode == "grant_after_commit":
    issue()
    os._exit(92)
elif mode == "resolution_before_reservation":
    issue()

    def exit_before(self, *args):
        os._exit(93)

    with patch.object(Transaction, "reserve", exit_before):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_after_reservation":
    issue()
    original_reserve = Transaction.reserve

    def exit_after(self, *args):
        original_reserve(self, *args)
        os._exit(94)

    with patch.object(Transaction, "reserve", exit_after):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_after_rng":
    issue()
    resolve = __import__("ttrpg_engine.commands", fromlist=["resolve_pf2e_check"]).resolve_pf2e_check

    def exit_after_rng(*args, **kwargs):
        resolved = resolve(*args, **kwargs)
        os._exit(95)
        return resolved

    with patch("ttrpg_engine.commands.resolve_pf2e_check", exit_after_rng):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_during_persistence":
    issue()
    original_commit = Transaction.commit_outcome

    def exit_during_commit(self, *args):
        original_commit(self, *args)
        os._exit(96)

    with patch.object(Transaction, "commit_outcome", exit_during_commit):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_mid_persistence":
    issue()
    original_commit = Transaction.commit_outcome

    def exit_after_receipt_write(self, *args):
        self._db = ExitAfterStatement(
            self._db, "INSERT INTO roll_receipts", 98,
        )
        original_commit(self, *args)

    with patch.object(Transaction, "commit_outcome", exit_after_receipt_write):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
elif mode == "resolution_after_commit":
    issue()
    with patch(RANDOM, return_value=8):
        check_handler(CommandService(repository), grants.lookup)(declared, PLAYER)
    os._exit(97)
elif mode in {"resolve_concurrently", "replay_concurrently"}:
    import json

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
    raise ValueError("unknown runtime recovery mode")
