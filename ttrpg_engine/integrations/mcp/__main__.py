"""Launch the authenticated, synthetic-only local MCP profile."""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from ttrpg_engine.api import GrantedCheckExecutor, ServiceAPI
from ttrpg_engine.commands import ActionSlot, CommandService
from ttrpg_engine.contracts import Role, Visibility
from ttrpg_engine.integrations.mcp.adapter import McpAdapter, McpSession
from ttrpg_engine.integrations.mcp.protocol import McpProtocol
from ttrpg_engine.integrations.mcp.stdio import serve_stdio
from ttrpg_engine.security import CampaignAuthorization, Membership, Session
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError

CAMPAIGN_ID = "synthetic-connectivity"
ACTOR_ID = "practice-scout"
PRINCIPAL_ID = "practice-player"
GRANT = ActionSlot(
    CAMPAIGN_ID, ACTOR_ID, PRINCIPAL_ID, None, "practice-check-1", "practice-intent-1",
    0, Visibility.PUBLIC, dc=15, modifier=4, action_budget=1,
)


class _LocalDirectory:
    def __init__(self) -> None:
        self.active: Session | None = None

    def session(self, digest: bytes) -> Session | None:
        if self.active is not None and secrets.compare_digest(digest, self.active.digest):
            return self.active
        return None

    def membership(self, campaign_id: str, principal_id: str) -> Membership | None:
        if (campaign_id, principal_id) == (CAMPAIGN_ID, PRINCIPAL_ID):
            return Membership(campaign_id, principal_id, Role.PLAYER, frozenset({ACTOR_ID}))
        return None


def _projection_key(directory: Path) -> bytes:
    path = directory / "public-ids.key"
    if not path.exists():
        # Publish a complete private key atomically, including on simultaneous first launch.
        with NamedTemporaryFile(dir=directory) as staged:
            staged.write(secrets.token_bytes(32))
            staged.flush()
            try:
                os.link(staged.name, path)
            except FileExistsError:
                pass
    return path.read_bytes()


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    custom_directory = os.environ.get("TTRPG_MCP_DATA_DIR")
    directory = (Path(custom_directory) if custom_directory else
                 Path.home() / ".local/share/ttrpg-engine/connectivity")
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        repository = SQLiteRepository(directory / "connectivity.sqlite3")
        with repository.transaction() as transaction:
            try:
                transaction.campaign_revision(CAMPAIGN_ID)
            except StorageError:
                transaction.create_campaign(CAMPAIGN_ID)
        local = _LocalDirectory()
        auth = CampaignAuthorization(local, token_key=secrets.token_bytes(32))
        executor = GrantedCheckExecutor(
            CommandService(repository), lambda command: GRANT if command.action_id == GRANT.action_id else None,
        )
        adapter = McpAdapter(ServiceAPI(
            auth=auth, command_service=executor, repository=repository, require_tls=False,
            public_id_key=_projection_key(directory),
        ))
    except (OSError, StorageError, ValueError):
        print("Could not start the synthetic MCP fixture", file=sys.stderr)
        return 1

    def bind() -> McpProtocol:
        # Starting this OS process grants one fixed local player identity.
        # Client-supplied JSON cannot set the principal or the engine credential.
        token, local.active = auth.issue(PRINCIPAL_ID)
        return adapter.protocol(McpSession(CAMPAIGN_ID, {"Authorization": f"Bearer {token}"}))

    serve_stdio(sys.stdin.buffer, sys.stdout.buffer, bind)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
