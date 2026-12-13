"""Test-only process interruption and bounded interprocess synchronization."""

from __future__ import annotations

import os
import select
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


class ExitAfterStatement:
    """Delegate real transaction SQL, then exit after one selected statement."""

    def __init__(self, connection: Any, statement: str, exit_code: int) -> None:
        self._connection = connection
        self._statement = " ".join(statement.lower().split())
        self._exit_code = exit_code

    def execute(self, query: str, params: Sequence[Any] = ()) -> Any:
        cursor = self._connection.execute(query, params)
        if self._statement in " ".join(query.lower().split()):
            os._exit(self._exit_code)
        return cursor


def run_gated_processes(
    command: Sequence[str],
    *,
    count: int,
    cwd: str | Path,
    env: Mapping[str, str],
    timeout: float = 20,
) -> list[subprocess.CompletedProcess[str]]:
    """Wait for every child at READY, release all contenders, and reap them."""
    processes = [
        subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        for _ in range(count)
    ]
    deadline = time.monotonic() + timeout
    try:
        for process in processes:
            if process.stdout is None:
                raise RuntimeError("child stdout pipe unavailable")
            remaining = deadline - time.monotonic()
            ready, _, _ = select.select([process.stdout], [], [], max(remaining, 0))
            if not ready or process.stdout.readline().rstrip("\n") != "READY":
                raise TimeoutError("child did not reach the resolution barrier")

        for process in processes:
            if process.stdin is None:
                raise RuntimeError("child stdin pipe unavailable")
            process.stdin.write("GO\n")
            process.stdin.flush()

        results: list[subprocess.CompletedProcess[str]] = []
        for process in processes:
            remaining = deadline - time.monotonic()
            stdout, stderr = process.communicate(timeout=max(remaining, 0))
            results.append(subprocess.CompletedProcess(
                command, process.returncode, stdout, stderr,
            ))
        return results
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            if process.poll() is None:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
