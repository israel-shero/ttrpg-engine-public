"""Hosted synthetic PostgreSQL gateway and explicit operator bootstrap."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import replace
from importlib import import_module
from wsgiref.types import WSGIApplication

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.commands.grants import DurableCheckGrants
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.integrations.mcp.__main__ import CAMPAIGN_ID, GRANT
from ttrpg_engine.migration.player_checkpoint import ReviewedPlayerCheckpoint
from ttrpg_engine.operations.staging import CheckpointSession, build_checkpoint_gateway, build_gateway
from ttrpg_engine.operations.staging_rehearsal import CAMPAIGN as REHEARSAL_CAMPAIGN
from ttrpg_engine.operations.staging_rehearsal import _command
from ttrpg_engine.projections.campaigns import CampaignLabel, PartyMember
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.security import Membership
from ttrpg_engine.storage.postgres import Connection, PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError

CHECKPOINT_CAMPAIGN = "synthetic-checkpoint-rehearsal"
_CHECKPOINT_COMMAND = _command(
    "checkpoint-first-check", "pf2e.check", 0, campaign=CHECKPOINT_CAMPAIGN,
    actor=GRANT.actor_id, visibility=Visibility.PUBLIC,
)
_CHECKPOINT_SECOND_COMMAND = _command(
    "checkpoint-second-check", "pf2e.check", 1, campaign=CHECKPOINT_CAMPAIGN,
    actor=GRANT.actor_id, visibility=Visibility.PUBLIC,
)
_CHECKPOINT = CheckpointSession(
    Membership(CHECKPOINT_CAMPAIGN, GRANT.owner_id, Role.PLAYER, frozenset({GRANT.actor_id})),
    CampaignLabel("Checkpoint Rehearsal", "pf2e", PF2E_REMASTER_RULES_VERSION),
    (PartyMember(GRANT.actor_id, "Practice Scout", Visibility.PUBLIC, (12, 12), Visibility.PUBLIC),),
    ReviewedPlayerCheckpoint(
        "Synthetic rehearsal", "trailhead", "Practice Trail", "exploration",
        "The scout reaches a fork in the trail.", ("Examine the trail markers.",),
    ),
    (_CHECKPOINT_COMMAND, _CHECKPOINT_SECOND_COMMAND),
)


def _bootstrap_checkpoint_grants(repository: SQLiteRepository | PostgresRepository) -> None:
    grants = DurableCheckGrants(repository)
    issuer = ActorAccess(CHECKPOINT_CAMPAIGN, "operator", Role.TRUSTED_GM)
    with repository.transaction() as tx:
        revision = tx.campaign_revision(CHECKPOINT_CAMPAIGN)
    for command in _CHECKPOINT.reviewed_commands[:revision + 1]:
        slot = replace(
            GRANT, campaign_id=CHECKPOINT_CAMPAIGN, action_id=command.action_id,
            intent_id=command.intent_id, expected_revision=command.expected_revision,
            action_budget=GRANT.action_budget + command.expected_revision,
        )
        grants.issue(command, slot, issuer)


def _settings(migrate: bool) -> tuple[Callable[[], Connection], str]:
    driver = import_module("psycopg")
    parse = import_module("psycopg.conninfo").conninfo_to_dict
    name = "TTRPG_STAGING_MIGRATION_DSN" if migrate else "TTRPG_STAGING_RUNTIME_DSN"
    options = parse(os.environ[name])
    host = options.get("host", "")
    if (not host or "," in host or host.startswith("/") or options.get("sslmode") != "verify-full"
            or any(key in options for key in ("service", "hostaddr"))):
        raise ValueError("staging requires a direct PostgreSQL hostname and verified TLS")

    def connect() -> Connection:
        connection = driver.connect(**(options | {"connect_timeout": "8"}))
        try:
            if connection.info.parameter_status("server_encoding") != "UTF8":
                raise StorageError("staging database must use UTF-8")
        except BaseException:
            connection.close()
            raise
        return connection

    return connect, os.environ["TTRPG_STAGING_SCHEMA"]


def bootstrap(connect: Callable[[], Connection], schema: str, *, rehearsal: bool = False,
              checkpoint_session: bool = False) -> None:
    repository = PostgresRepository(connect, schema=schema)
    with repository.transaction() as transaction:
        campaigns: tuple[str, ...] = (CAMPAIGN_ID, REHEARSAL_CAMPAIGN) if rehearsal else (CAMPAIGN_ID,)
        if checkpoint_session:
            campaigns += (CHECKPOINT_CAMPAIGN,)
        for campaign in campaigns:
            try:
                transaction.campaign_revision(campaign)
            except StorageError:
                transaction.create_campaign(campaign)
    if checkpoint_session:
        _bootstrap_checkpoint_grants(repository)


def create_app() -> WSGIApplication:
    connect, schema = _settings(migrate=False)
    repository = PostgresRepository(connect, schema=schema, migrate=False)
    key = bytes.fromhex(os.environ["TTRPG_STAGING_PUBLIC_ID_KEY"])
    token = os.environ["TTRPG_STAGING_GATEWAY_TOKEN"]
    host = os.environ["TTRPG_STAGING_HOST"]
    if os.environ.get("TTRPG_STAGING_CHECKPOINT_SESSION") == "1":
        return build_checkpoint_gateway(repository, key, gateway_token=token, allowed_host=host, config=_CHECKPOINT)
    with repository.transaction() as transaction:
        transaction.campaign_revision(CAMPAIGN_ID)
    return build_gateway(
        repository, key, gateway_token=token, allowed_host=host,
        campaign_discovery=os.environ.get("TTRPG_STAGING_CAMPAIGN_DISCOVERY") == "1",
        rehearsal_operator_token=os.environ.get("TTRPG_STAGING_REHEARSAL_OPERATOR_TOKEN"),
    )


if __name__ == "__main__":
    try:
        bootstrap(
            *_settings(migrate=True),
            rehearsal=os.environ.get("TTRPG_STAGING_BOOTSTRAP_REHEARSAL") == "1",
            checkpoint_session=os.environ.get("TTRPG_STAGING_BOOTSTRAP_CHECKPOINT") == "1",
        )
    except Exception:
        print("Synthetic PostgreSQL bootstrap failed", file=sys.stderr)
        raise SystemExit(1) from None
