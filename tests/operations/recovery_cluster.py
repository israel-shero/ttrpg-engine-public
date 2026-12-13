"""Start an invocation-owned PostgreSQL cluster for the local recovery drill."""

import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def private_cluster():
    import psycopg

    binaries = Path(os.environ["REC02_PG_BIN"]).resolve(strict=True)
    if os.getenv("PGSERVICE") or os.getenv("PGHOSTADDR"):
        raise ValueError("unset PGSERVICE and PGHOSTADDR for local recovery tests")
    # Short paths also fit the macOS Unix socket limit.
    with tempfile.TemporaryDirectory(prefix="rec02-", dir="/tmp") as temp:
        root = Path(temp)
        sockets = root / "socket"
        sockets.mkdir(mode=0o700)
        data = root / "data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        subprocess.run([binaries / "initdb", "-D", data, "-U", "rec02", "--no-locale",
                        "-E", "UTF8", "--auth-local=trust", "--auth-host=reject"],
                       env=env, check=True, timeout=60, stdout=subprocess.DEVNULL)
        control = [binaries / "pg_ctl", "-D", data, "-w", "-t", "30"]
        options = f"-c listen_addresses= -k {sockets} -c unix_socket_permissions=0700"
        try:
            subprocess.run([*control, "-l", root / "postgres.log", "-o", options, "start"],
                           env=env, check=True, timeout=40, stdout=subprocess.DEVNULL)
            dsn = f"host={sockets} port=5432 dbname=postgres user=rec02 connect_timeout=5"
            with psycopg.connect(dsn) as db:
                if db.execute("SHOW listen_addresses").fetchone() != ("",):
                    raise RuntimeError("PostgreSQL must not listen on TCP")
            yield root, dsn
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run([*control, "-m", "fast", "stop"], env=env, check=True, timeout=40,
                               stdout=subprocess.DEVNULL)
