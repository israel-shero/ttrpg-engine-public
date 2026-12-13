"""Opt-in authenticated Gunicorn recovery drill against private PostgreSQL."""

import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPConnection, RemoteDisconnected
from pathlib import Path

from tests.operations.recovery_cluster import private_cluster
from tests.operations.test_staging_mcp import rpc
from ttrpg_engine.commands import ActionSlot, ActorAccess, CommandService
from ttrpg_engine.contracts import Command, Role, Visibility
from ttrpg_engine.operations.runtime_gateway import ACTOR, CAMPAIGN, GM
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.storage.postgres import PostgresRepository


@dataclass
class Outcome:
    rows: dict
    gm_state: dict
    gm_events: tuple
    gm_receipt: dict
    public_state: dict
    public_events: dict


@unittest.skipUnless(os.getenv("REC02_PG_BIN"), "set REC02_PG_BIN for the private Gunicorn drill")
class GatewayRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root, cls.dsn = cls.enterClassContext(private_cluster())

    def connect(self):
        import psycopg

        return psycopg.connect(self.dsn, options="-c statement_timeout=5000")

    def repository(self, migrate=False):
        return PostgresRepository(self.connect, schema=self.schema, migrate=migrate)

    def setUp(self):
        self.schema = self._testMethodName
        with self.connect() as db:
            db.execute(f'CREATE SCHEMA "{self.schema}"')
        with self.repository(migrate=True).transaction() as tx:
            tx.create_campaign(CAMPAIGN)
        self.key = secrets.token_bytes(32)
        self.player = secrets.token_urlsafe(32)
        self.gm = secrets.token_urlsafe(32)

    def start(self, workers=1):
        self.run_dir = Path(tempfile.mkdtemp(dir=self.root))
        config = dict(dsn=self.dsn, schema=self.schema, key=self.key.hex(), player=self.player, gm=self.gm)
        (self.run_dir / "config").write_text(json.dumps(config))
        module = "tests.operations.recovery_wsgi"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "GUNICORN_"))}
        with (self.run_dir / "server.log").open("wb") as log:
            self.master = subprocess.Popen(
                [sys.executable, "-m", "gunicorn", "--config", f"python:{module}",
                 "--bind", "127.0.0.1:0", "--workers", str(workers), "--worker-class", "sync",
                 "--timeout", "45", "--graceful-timeout", "5", f"{module}:create_app()"],
                env=env | {"REC02_RUN": str(self.run_dir)}, stdout=log, stderr=log,
                start_new_session=True,
            )
        self.addCleanup(self.stop, self.master)
        self.wait_for(lambda: len(self.ready()) == workers, "Gunicorn startup")
        self.port = next(iter(self.ready().values()))

    @staticmethod
    def stop(master):
        if master.poll() is None:
            master.terminate()
            try:
                master.wait(timeout=15)
            except subprocess.TimeoutExpired:
                # Only this Popen's private session, never a shared process group.
                if master.poll() is None and os.getpgid(master.pid) == master.pid:
                    os.killpg(master.pid, signal.SIGKILL)
                master.wait(timeout=5)
                raise

    def ready(self):
        return {int(pid): int(port) for path in self.run_dir.glob("ready-*")
                for _, pid, port in [path.name.split("-")]}

    def wait_for(self, predicate, description):
        deadline = time.monotonic() + 15
        while self.master.poll() is None and time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail(f"{description} failed: {(self.run_dir / 'server.log').read_text()[-2000:]}")

    def request(self, token, tool, **args):
        client = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            body = json.dumps(rpc("tools/call", name=tool, arguments=args))
            client.request("POST", "/mcp", body, {"Authorization": f"Bearer {token}",
                                                  "Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def call(self, token, tool, **args):
        status, frame = self.request(token, tool, **args)
        self.assertEqual(status, 200)
        return self.decode(frame)

    def decode(self, frame):
        data = frame["result"]["structuredContent"]
        self.assertEqual(frame, {"jsonrpc": "2.0", "id": 1, "result": {
            "structuredContent": data, "content": [{"type": "text", "text": json.dumps(data)}],
        }})
        return data

    def issue(self, workers=1):
        self.start(workers)
        declaration = dict(decision="inspect-ford", target="crossing", revision=0, dc=17)
        self.assertEqual(self.request("invalid", "get_current_check")[0], 401)
        self.assertIn("error", self.request(self.player, "issue_exploration_check", **declaration)[1])
        self.assertEqual(self.call(self.gm, "issue_exploration_check", **declaration), {"status": "issued"})
        current = self.call(self.player, "get_current_check")
        self.command = current["command"]
        self.assertEqual(current, {"command": self.command})
        self.assertEqual(self.command["target_id"], "crossing")
        self.assertEqual(self.command["parameters"], {})
        self.assertEqual(self.call(self.gm, "get_current_check"), current | {"revision": 0})
        self.assertIn("error", self.request(self.gm, "submit_command", command=self.command)[1])
        self.initial = self.snapshot()
        self.assertEqual(self.initial["campaigns"], [(CAMPAIGN, 0)])
        self.assertEqual(len(self.initial["action_grants"]), 1)
        grant = json.loads(self.initial["action_grants"][0][-1])
        self.assertEqual(grant["command"], self.command)
        self.assertEqual(grant["runtime_issuer"], GM)
        self.assertEqual(grant["slot"]["action_budget"], 6)
        for name in ("intents", "roll_receipts", "events", "command_results"):
            self.assertEqual(self.initial[name], [])
        self.assertEqual(self.draws(), [])

    def draws(self):
        path = self.root / self.schema
        if not path.exists():
            return []
        return [tuple(map(int, line.split())) for line in path.read_text().splitlines()]

    def snapshot(self):
        # Compare entire rows, including reservation and private cached result.
        tables = ("campaigns", "action_grants", "intents", "roll_receipts", "events", "command_results")
        with self.connect() as db:
            return {name: db.execute(f'SELECT * FROM "{self.schema}".ttrpg_{name} ORDER BY 1, 2').fetchall()
                    for name in tables}

    def submit(self):
        return self.call(self.player, "submit_command", command=self.command)

    def outcome(self):
        state = self.snapshot()
        self.assertEqual(state["campaigns"], [(CAMPAIGN, 1)])
        self.assertEqual(state["action_grants"], self.initial["action_grants"])
        for rows in state.values():
            self.assertEqual(len(rows), 1)
        with self.repository().transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN), 1)
            events = tx.events(CAMPAIGN)
            event, = events
            receipt = tx.receipt(CAMPAIGN, event.receipt_id)
        self.assertEqual((event.sequence, event.actor_id, event.event_type), (1, ACTOR, "check.resolved"))
        self.assertEqual(event.payload["action_id"], self.command["action_id"])
        self.assertEqual(event.payload["action_cost"], 1)
        check = receipt["check"]
        self.assertEqual(check["dc"], 17)
        self.assertEqual(check["raw_draws"], [check["selected_die"]])
        self.assertEqual(check["total"], check["selected_die"] + 4)
        request = self.command["request_id"]
        self.assertEqual(state["intents"][0][1], request)
        self.assertEqual(state["command_results"][0][:2], (CAMPAIGN, request))
        self.assertEqual(json.loads(state["command_results"][0][-1]), {
            "status": "committed", "event_id": event.event_id, "receipt_id": event.receipt_id,
            "degree": check["final_degree"],
        })
        gm = CampaignViews(ViewAccess(CAMPAIGN, Role.TRUSTED_GM), events, public_id_key=self.key)
        player = CampaignViews(ViewAccess(CAMPAIGN, Role.PLAYER), events, public_id_key=self.key)
        full = gm.gm_receipt(event.receipt_id, {(CAMPAIGN, event.receipt_id): receipt})
        self.assertEqual(full, {"id": event.receipt_id, "receipt": receipt})
        self.assertEqual(gm.gm_events(), (event.to_canonical_dict(),))
        self.assertEqual(gm.gm_state(), {"campaign_id": CAMPAIGN, "revision": 1, "world_time": 0})
        item, = player.public_events()["events"]
        self.assertEqual(item, {"id": item["id"], "kind": "check", "receipt": item["receipt"]})
        self.assertNotEqual(item["id"], event.event_id)
        self.assertNotEqual(item["receipt"], event.receipt_id)
        self.assertEqual(player.public_state(), {"last_event": item["id"]})
        return Outcome(state, gm.gm_state(), gm.gm_events(), full, player.public_state(), player.public_events())

    def player_replay(self, reply, before):
        item = before.public_events["events"][0]
        draws = self.draws()
        self.assertEqual(reply, {"result": {"status": "committed", "public_receipt_id": item["receipt"]}})
        self.assertEqual(self.submit(), reply)
        self.assertEqual(self.call(self.player, "get_action_status", actor_id=ACTOR,
                                   action_id=self.command["action_id"]),
                         {"status": "committed", "action_id": self.command["action_id"]})
        self.assertEqual(self.call(self.player, "list_events", cursor=None, limit=10),
                         {"items": [item], "limit": 10, "next_cursor": None})
        self.assertEqual(self.call(self.player, "get_public_receipt", receipt_id=item["receipt"]),
                         {"id": item["receipt"], "status": "recorded",
                          "degree": before.gm_receipt["receipt"]["check"]["final_degree"]})
        self.unavailable("get_public_receipt", "Receipt not found", receipt_id=before.gm_receipt["id"])
        self.assertEqual(self.call(self.player, "get_current_check"), {"command": None})
        self.assertEqual(self.draws(), draws)

    def unavailable(self, tool, message, code="not_found", **args):
        status, denied = self.request(self.player, tool, **args)
        self.assertEqual(status, 200)
        self.assertEqual(denied, {"jsonrpc": "2.0", "id": 1, "result": {
            "isError": True, "content": [{"type": "text", "text": message}],
            "structuredContent": {"error": {"code": code, "retryable": False}},
        }})

    def verify_replay(self, reply, before):
        self.player_replay(reply, before)
        self.assertEqual(self.call(self.gm, "get_current_check"), {"command": None, "revision": 1})
        self.assertEqual(self.outcome(), before)

    def test_http_restart(self):
        self.issue()
        reply = self.submit()
        self.assertEqual(self.draws(), [(next(iter(self.ready())), 20)])
        before = self.outcome()
        self.verify_replay(reply, before)
        self.stop(self.master)
        self.start()
        self.verify_replay(reply, before)
        self.assertEqual(len(self.draws()), 1)

    def test_secret_history_restart(self):
        self.issue()
        reply = self.submit()
        public = self.outcome()
        draws = self.draws()
        # The runtime issues public checks only. Seed a private second event
        # locally, then exercise discovery and replay solely through HTTP.
        secret = Command.from_mapping(self.command | {
            "expected_revision": 1, "visibility": "secret",
            "request_id": "private-request", "intent_id": "private-intent", "action_id": "private-action",
        })
        slot = ActionSlot(CAMPAIGN, secret.actor_id, GM, secret.target_id, secret.action_id,
                          secret.intent_id, 1, Visibility.SECRET, dc=24, modifier=2, action_budget=6)
        service = CommandService(self.repository())
        access = ActorAccess(CAMPAIGN, GM, Role.TRUSTED_GM)
        hidden = service.resolve(service.declare(secret, slot, access), access)
        self.assertEqual(self.call(self.gm, "issue_exploration_check", decision="new-path",
                                   target="trail", dc=18, revision=2), {"status": "issued"})
        current = self.call(self.gm, "get_current_check")
        self.assertEqual(current["revision"], 2)
        self.assertEqual(current["command"]["expected_revision"], 2)
        state = self.snapshot()
        for restart in (False, True):
            if restart:
                self.stop(self.master)
                self.start()
            self.player_replay(reply, public)
            self.unavailable("get_public_receipt", "Receipt not found", receipt_id=hidden["receipt_id"])
            self.unavailable("get_action_status", "Action status not found",
                             actor_id=ACTOR, action_id=secret.action_id)
            self.unavailable("submit_command", "Public commands must use the session campaign",
                             code="access_denied", command=secret.to_mapping())
            self.assertEqual(self.call(self.gm, "get_current_check"), current)
            self.assertEqual(self.draws(), draws)
            self.assertEqual(self.snapshot(), state)
            with self.repository().transaction() as tx:
                events = tx.events(CAMPAIGN)
                receipts = {(CAMPAIGN, e.receipt_id): tx.receipt(CAMPAIGN, e.receipt_id) for e in events}
            gm = CampaignViews(ViewAccess(CAMPAIGN, Role.TRUSTED_GM), events, public_id_key=self.key)
            player = CampaignViews(ViewAccess(CAMPAIGN, Role.PLAYER), events, public_id_key=self.key)
            self.assertEqual(player.public_events(), public.public_events)
            self.assertEqual(player.public_state(), public.public_state)
            self.assertEqual(gm.gm_state(), public.gm_state | {"revision": 2})
            self.assertEqual(gm.gm_events(), public.gm_events + (events[1].to_canonical_dict(),))
            self.assertEqual(events[1].visibility, Visibility.SECRET)
            self.assertEqual(gm.gm_receipt(events[0].receipt_id, receipts), public.gm_receipt)
            private = gm.gm_receipt(hidden["receipt_id"], receipts)
            self.assertEqual(private["receipt"]["check"]["dc"], 24)
            self.assertEqual(private["receipt"], receipts[CAMPAIGN, hidden["receipt_id"]])

    def blocked(self, phase):
        marker = self.run_dir / "blocked"
        self.wait_for(marker.exists, phase)
        info = json.loads(marker.read_text())
        self.assertEqual(info["master"], self.master.pid)
        self.assertIn(info["worker"], self.ready())
        self.assertEqual(info["phase"], phase)
        self.assertEqual(info["revision"], 1)
        self.assertEqual(info["receipt"]["check"]["dc"], 17)
        self.assertEqual(self.draws(), [(info["worker"], 20)])
        return info

    def interrupted(self, phase):
        self.issue()
        (self.run_dir / "arm").write_text(phase)
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(self.submit)
            info = self.blocked(phase)
            pid = info["worker"]
            self.assertFalse(request.done())
            if phase == "precommit":
                self.assertEqual(self.snapshot(), self.initial)
                with self.connect() as db:
                    owner = db.execute("""
                        SELECT application_name, state FROM pg_stat_activity
                        WHERE pid = %s AND backend_xid IS NOT NULL
                    """, (info["backend"],)).fetchone()
                    self.assertEqual(owner, (f"rec02-{pid}", "idle in transaction"))
            else:
                before = self.outcome()
                self.assertEqual(before.gm_receipt, {"id": info["receipt_id"], "receipt": info["receipt"]})
            (self.run_dir / f"kill-{pid}").touch()
            with self.assertRaises((RemoteDisconnected, ConnectionResetError)):
                request.result(timeout=10)
        replacement, = self.wait_for(lambda: self.ready().keys() - {pid}, "worker replacement")
        self.assertIn(f"Worker (pid:{pid}) was sent SIGKILL", (self.run_dir / "server.log").read_text())
        self.assertIsNone(self.master.poll())
        print(f"{phase}: master={self.master.pid} killed={pid} backend={info['backend']} "
              f"replacement={replacement}", flush=True)
        if phase == "precommit":
            with self.connect() as db:
                db.autocommit = True
                self.wait_for(lambda: db.execute("SELECT pid FROM pg_stat_activity WHERE pid=%s",
                                                 (info["backend"],)).fetchone() is None, "backend exit")
            self.assertEqual(self.snapshot(), self.initial)
            self.assertEqual(self.call(self.player, "get_current_check"), {"command": self.command})
            reply = self.submit()
            self.assertEqual(self.draws(), [(pid, 20), (replacement, 20)])
            before = self.outcome()
            self.assertNotEqual(before.gm_receipt["id"], info["receipt_id"])
        else:
            reply = self.decode(info["frame"])
            self.assertEqual(self.outcome(), before)
            self.assertEqual(self.draws(), [(pid, 20)])
        self.verify_replay(reply, before)

    def test_precommit_kill(self):
        self.interrupted("precommit")

    def test_postcommit_kill(self):
        self.interrupted("postcommit")

    def test_lock_contention(self):
        self.issue(workers=2)
        (self.run_dir / "arm").write_text("precommit")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.submit)
            info = self.blocked("precommit")
            second = pool.submit(self.submit)
            waiter, = self.ready().keys() - {info["worker"]}
            try:
                with self.connect() as db:
                    # Each poll needs a fresh pg_stat_activity snapshot.
                    db.autocommit = True

                    def lock_wait():
                        return db.execute("""
                            SELECT pid, wait_event, pg_blocking_pids(pid)
                            FROM pg_stat_activity
                            WHERE application_name = %s AND wait_event_type = 'Lock'
                              AND query LIKE '%%ttrpg_campaigns%%FOR UPDATE%%'
                              AND %s = ANY(pg_blocking_pids(pid))
                        """, (f"rec02-{waiter}", info["backend"])).fetchone()

                    blocked = self.wait_for(lock_wait, "campaign row lock contention")
                    print(f"workers={info['worker']},{waiter} waiting backend, lock, blockers={blocked}", flush=True)
                    self.assertFalse(second.done())
                    self.assertEqual(self.snapshot(), self.initial)
            finally:
                (self.run_dir / f"release-{info['worker']}").touch()
            reply = first.result(timeout=10)
            self.assertEqual(second.result(timeout=10), reply)
        self.assertEqual(self.draws(), [(info["worker"], 20)])
        self.verify_replay(reply, self.outcome())
