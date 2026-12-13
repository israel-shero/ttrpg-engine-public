"""Verify role-filtered views of the same durable encounter replay."""

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests.combat.test_runtime_encounter import CAMPAIGN, RANDOM, STRIDE, Directory
from tests.storage.postgres.test_parity import DisposablePostgres
from ttrpg_engine.combat.runtime_encounter import ACTOR, GM, OPPONENT, PLAYER, RuntimeEncounterService
from ttrpg_engine.commands import ActorAccess, CommandService, check_handler
from ttrpg_engine.commands.grants import DurableCheckGrants, RuntimeCheckPolicy
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.operations.staging_rehearsal import _command
from ttrpg_engine.projections import CampaignViews, ProjectionError, ViewAccess
from ttrpg_engine.projections.encounters import project_encounter
from ttrpg_engine.security import AccessDenied, CampaignAuthorization
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository


class EncounterViewTests(unittest.TestCase):
    def prepare_repository(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "encounter.sqlite"
        self.reopen = lambda: SQLiteRepository(path)

    def setUp(self):
        self.prepare_repository()
        self.repo = self.reopen()
        with self.repo.transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        self.directory = Directory()
        self.auth = CampaignAuthorization(self.directory, token_key=bytes(32), clock=lambda: 1200)
        self.player = self.login(PLAYER)
        self.gm = self.login(GM)
        self.service = self.open_service()

    def login(self, principal):
        token, session = self.auth.issue(principal)
        self.directory.sessions[session.digest] = session
        return token

    def open_service(self, campaign=CAMPAIGN):
        return RuntimeEncounterService(
            self.reopen(), self.auth, campaign_id=campaign, window_key=bytes(range(32)), clock=lambda: 1200,
        )

    def submit(self, token, action, path=None):
        self.service.execute(token, request_id=action, window=self.service.window(token), action=action, path=path)

    def start(self):
        with patch(RANDOM, side_effect=[18, 0]):
            self.submit(self.gm, "start")
        self.submit(self.gm, "advance")

    def views(self, service):
        return tuple(service.project(token, project_encounter) for token in (self.player, self.gm))

    def public_exploration(self):
        with self.repo.transaction() as tx:
            views = CampaignViews(ViewAccess(CAMPAIGN, Role.PLAYER), tx.events(CAMPAIGN), public_id_key=bytes(32))
            page = views.public_events()
            receipt = views.public_receipt(page["events"][0]["receipt"], lambda rid: tx.receipt(CAMPAIGN, rid))
            return views.public_state(), page, receipt

    def test_committed_views_restart_and_preserve_public_exploration(self):
        self.assertEqual(self.service.project(self.player, project_encounter),
                         {"phase": "exploration", "encounter": None})
        self.assertEqual(self.service.project(self.gm, project_encounter),
                         {"phase": "exploration", "campaign_id": CAMPAIGN, "revision": 0, "encounter": None})
        grants = DurableCheckGrants(self.repo)
        policy = RuntimeCheckPolicy(PLAYER, frozenset({"trail"}), frozenset({4}), 6)
        check = _command("trail", "pf2e.check", 0, campaign=CAMPAIGN, actor=ACTOR, target="trail",
                         visibility=Visibility.PUBLIC)
        grants.issue_runtime(check, policy, ActorAccess(CAMPAIGN, GM, Role.TRUSTED_GM), dc=15, modifier=4, cost=1)
        with patch(RANDOM, return_value=13):
            check_handler(CommandService(self.repo), grants.lookup)(check, ActorAccess(CAMPAIGN, PLAYER, Role.PLAYER))
        exploration = self.public_exploration()

        self.start()
        self.submit(self.player, "stride", STRIDE)
        with patch(RANDOM, side_effect=[19, 2]):
            self.submit(self.player, "strike")
        player, gm = self.views(self.service)
        self.assertEqual(player, {
            "phase": "active",
            "encounter": {
                "owned_actor": {"actor_id": ACTOR, "hp": 24, "actions": 1},
                "your_turn": True,
                "participants": [
                    {"actor_id": OPPONENT, "position": [4, 2], "conditions": ["off-guard"]},
                    {"actor_id": ACTOR, "position": [3, 2], "conditions": []},
                ],
            },
        })
        gm_participants = {row["actor_id"]: row for row in gm["encounter"]["participants"]}
        self.assertEqual(gm["revision"], 5)
        self.assertEqual(gm["encounter"]["current_actor"], ACTOR)
        self.assertEqual(gm["encounter"]["sword_off_guard"], [{"target": OPPONENT, "source": ACTOR}])
        self.assertEqual(gm_participants[OPPONENT]["hp"], 14)
        self.assertEqual(gm_participants[OPPONENT]["ac"], 16)
        self.assertEqual(gm_participants[OPPONENT]["initiative_modifier"], 4)
        self.assertEqual(gm_participants[ACTOR]["weapons"]["sword"]["attack_modifier"], 8)

        with patch(RANDOM, side_effect=AssertionError("encounter view drew dice")):
            self.assertEqual(self.views(self.open_service()), (player, gm))
            self.submit(self.gm, "conclude")
            ended = self.views(self.service)
            self.assertEqual(self.views(self.open_service()), ended)
        self.assertEqual([view["phase"] for view in ended], ["ended", "ended"])
        self.assertFalse(ended[0]["encounter"]["your_turn"])
        self.assertEqual(ended[0]["encounter"]["participants"], player["encounter"]["participants"])
        self.assertEqual(ended[0]["encounter"]["owned_actor"], player["encounter"]["owned_actor"])
        self.assertEqual(self.public_exploration(), exploration)
        with self.repo.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 6)
            private = [event for event in tx.events(CAMPAIGN) if event.visibility == Visibility.SECRET]
        rendered = json.dumps([player, gm, *ended])
        for event in private:
            self.assertNotIn(event.event_id, rendered)
            if event.receipt_id:
                self.assertNotIn(event.receipt_id, rendered)

    def test_private_fields_and_hidden_sources_cannot_change_player_output(self):
        self.start()
        replay = self.service.project(self.player, lambda snapshot: snapshot)
        original = project_encounter(replay)
        combat = replay.combat
        opponent = combat.fighters[OPPONENT]
        poisoned = replace(
            opponent, hp=0, defense=replace(opponent.defense, ac=99),
            conditions=frozenset({"secret-condition", "secret-condition-with-source"}),
            weapons={"private-weapon": replace(opponent.weapons["club"], attack_modifier=99)},
        )
        encounter = combat.encounter
        scout, guard = encounter.combatants
        reordered = replace(encounter, round_number=98, combatants=(
            replace(guard, initiative=987, actions=2, participant=replace(guard.participant, modifier=900)),
            scout,
        ))
        changed = replace(combat, fighters=dict(combat.fighters) | {OPPONENT: poisoned},
                          encounter=reordered, attacks={OPPONENT: 44})
        self.assertEqual(project_encounter(replace(replay, revision=10000, combat=changed, window=None)), original)

        hidden = replace(guard, participant=replace(guard.participant, hidden=True))
        hidden_turn = replace(reordered, combatants=(hidden, scout), current_actor=OPPONENT)
        baseline = replace(changed, encounter=replace(hidden_turn, current_actor=None))
        with_effect = replace(changed, encounter=hidden_turn, sword_off_guard={(ACTOR, OPPONENT)})
        secret_view = project_encounter(replace(replay, combat=with_effect))
        self.assertEqual(secret_view, project_encounter(replace(replay, combat=baseline)))
        self.assertEqual(secret_view["encounter"]["participants"],
                         [{"actor_id": ACTOR, "position": [1, 2], "conditions": []}])
        self.assertNotIn(OPPONENT, json.dumps(secret_view))

        gm = self.service.project(self.gm, lambda snapshot: snapshot)
        gm_view = project_encounter(replace(gm, combat=with_effect))
        gm_guard = gm_view["encounter"]["participants"][0]
        self.assertTrue(gm_guard["hidden"])
        self.assertEqual(gm_guard["conditions"], ["secret-condition", "secret-condition-with-source"])
        self.assertEqual(gm_view["encounter"]["sword_off_guard"], [{"target": ACTOR, "source": OPPONENT}])

    def test_campaign_actor_and_role_boundaries_fail_uniformly(self):
        self.start()
        replay = self.service.project(self.player, lambda snapshot: snapshot)
        for token, scope in (
            (self.player, {"actor_id": OPPONENT}),
            (self.gm, {"actor_id": ACTOR}),
            (self.player, {"campaign_id": "foreign-secret"}),
        ):
            with self.assertRaisesRegex(ProjectionError, "^Campaign view unavailable$"):
                self.service.project(token, lambda snapshot: project_encounter(snapshot, **scope))
        self.assertEqual(project_encounter(replay, campaign_id=CAMPAIGN, actor_id=ACTOR),
                         project_encounter(replay))
        for forged in (
            replace(replay, actor_id=OPPONENT),
            replace(replay, access=replace(replay.access, role=Role.TRUSTED_GM)),
            replace(replay, access=replace(replay.access, role="player")),
            replace(replay, access=replace(replay.access, campaign_id="foreign-secret")),
            replace(replay, combat=replace(replay.combat, fighters={})),
        ):
            with self.assertRaisesRegex(ProjectionError, "^Campaign view unavailable$"):
                project_encounter(forged)

        with self.assertRaises(AccessDenied):
            self.open_service("foreign-secret").project(self.player, project_encounter)
        membership = self.directory.members[PLAYER]
        for new in (
            replace(membership, actor_ids=frozenset({OPPONENT})),
            replace(membership, role=Role.TRUSTED_GM),
        ):
            self.directory.members[PLAYER] = new
            with self.assertRaises(AccessDenied):
                self.service.project(self.player, project_encounter)
        self.directory.members[PLAYER] = membership
        self.directory.sessions.clear()
        with self.assertRaises(AccessDenied):
            self.service.project(self.player, project_encounter)


@unittest.skipUnless(os.environ.get("TTRPG_TEST_POSTGRES_DSN"), "requires disposable PostgreSQL")
class PostgresEncounterViewTests(DisposablePostgres, EncounterViewTests):
    def prepare_repository(self):
        self.setup_postgres()
        self.reopen = lambda: PostgresRepository(self.connect, schema=self.schema, migrate=False)
