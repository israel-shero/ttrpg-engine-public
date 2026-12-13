"""Gunicorn hooks and production gateway factory for the private REC-02 drill."""

import json
import os
import signal
import time
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.operations.runtime_gateway import build_runtime_gateway
from ttrpg_engine.randomness.dice import ProductionRandomness
from ttrpg_engine.storage.postgres import PostgresRepository, Transaction


def when_ready(server):
    ip, port = server.LISTENERS[0].getsockname()
    if ip != "127.0.0.1":
        raise RuntimeError("recovery drill must be loopback-only")
    os.environ["REC02_HOST"] = f"{ip}:{port}"


def barrier(root, evidence):
    # The private controller can release this exact worker or have it kill
    # itself. Never signal a PID read from disk or supplied by an HTTP client.
    pid = os.getpid()
    pending = root / f"pending-{pid}"
    pending.write_text(json.dumps(dict(evidence, worker=pid, master=os.getppid())))
    pending.rename(root / "blocked")
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if (root / f"kill-{pid}").exists():
            os.kill(pid, signal.SIGKILL)
        if (root / f"release-{pid}").exists():
            return
        time.sleep(0.01)
    raise TimeoutError("recovery controller did not release worker")


def create_app():
    import psycopg

    root = Path(os.environ["REC02_RUN"])
    config = json.loads((root / "config").read_text())
    pid = os.getpid()

    def connect():
        return psycopg.connect(config["dsn"], application_name=f"rec02-{pid}")

    repo = PostgresRepository(connect, schema=config["schema"], migrate=False)
    host = os.environ["REC02_HOST"]
    app = build_runtime_gateway(
        repo, bytes.fromhex(config["key"]), player_token=config["player"],
        operator_token=config["gm"], allowed_host=host, require_https=False,
    )
    draw = ProductionRandomness.draw_die
    persist = Transaction.commit_outcome

    def count_draw(source, sides):
        with (root.parent / config["schema"]).open("a") as log:
            print(pid, sides, file=log)
        return draw(source, sides)

    def instrumented(environ, respond):
        # Sync workers run one request at a time. Only a new outcome can
        # consume the one-shot barrier. No fault controls travel over HTTP.
        evidence = {}

        def after_writes(tx, command, event, receipt, result):
            persist(tx, command, event, receipt, result)
            arm = root / "arm"
            if not arm.exists():
                return
            phase = arm.read_text()
            arm.unlink()
            evidence.update(phase=phase, backend=tx._db.info.backend_pid,
                            revision=tx.campaign_revision(command.campaign_id),
                            receipt=tx.receipt(command.campaign_id, event.receipt_id),
                            receipt_id=event.receipt_id)
            if phase == "precommit":
                barrier(root, evidence)

        with patch.object(ProductionRandomness, "draw_die", count_draw), \
                patch.object(Transaction, "commit_outcome", after_writes):
            # Hold even start_response until the gateway finishes serializing.
            headers = []
            body = app(environ, lambda *args: headers.append(args))
            if evidence.get("phase") == "postcommit":
                barrier(root, dict(evidence, frame=json.loads(b"".join(body))))
            respond(*headers[0])
            return body

    (root / f"ready-{pid}-{host.split(':')[1]}").touch()
    return instrumented
