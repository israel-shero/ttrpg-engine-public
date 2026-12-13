"""Exercise synthetic staging recovery with the real SQLite repository."""

from __future__ import annotations

import hashlib
import json
import stat
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from ttrpg_engine.commands import CHECK_ACTION, ActorAccess, CommandService
from ttrpg_engine.contracts import Command, Role
from ttrpg_engine.integrations.mcp.__main__ import CAMPAIGN_ID, GRANT, PRINCIPAL_ID
from ttrpg_engine.operations.backup import BackupError
from ttrpg_engine.operations.staging_backup import (
    DATABASE,
    FILES,
    MANIFEST,
    PROJECTION_KEY,
    backup_fixture,
    main,
    restore_fixture,
)
from ttrpg_engine.rulesets.pf2e.checks import PF2E_REMASTER_RULES_VERSION
from ttrpg_engine.storage.sqlite import SQLiteRepository


class StagingBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.repository = SQLiteRepository(self.source / DATABASE)
        with self.repository.transaction() as tx:
            tx.create_campaign(CAMPAIGN_ID)
        (self.source / PROJECTION_KEY).write_bytes(bytes(range(32)))
        self.snapshot = self.root / "snapshot"
        self.restored = self.root / "restored"

    def test_recovers_committed_history_and_private_projection_key(self) -> None:
        command = Command.from_mapping({
            "schema_version": 1,
            "campaign_id": CAMPAIGN_ID,
            "actor_id": GRANT.actor_id,
            "action_id": GRANT.action_id,
            "intent_id": GRANT.intent_id,
            "expected_revision": GRANT.expected_revision,
            "rules_version": PF2E_REMASTER_RULES_VERSION,
            "action": CHECK_ACTION,
            "target_id": None,
            "visibility": GRANT.visibility.value,
            "parameters": {},
            "request_id": "backup-recovery-check",
        })
        commands = CommandService(self.repository)
        access = ActorAccess(CAMPAIGN_ID, PRINCIPAL_ID, Role.PLAYER)
        declaration = commands.declare(command, GRANT, access)
        committed = commands.resolve(declaration, access)
        source = {name: (self.source / name).read_bytes() for name in FILES}
        (self.source / "unrelated.txt").write_text("outside snapshot scope")

        backup_fixture(self.source, self.snapshot)
        restore_fixture(self.snapshot, self.restored)

        manifest = json.loads((self.snapshot / MANIFEST).read_text())
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(set(manifest["sha256"]), set(FILES))
        self.assertEqual({p.name for p in self.snapshot.iterdir()}, {*FILES, MANIFEST})
        self.assertEqual({p.name for p in self.restored.iterdir()}, set(FILES))
        for name in FILES:
            self.assertEqual((self.source / name).read_bytes(), source[name])
            restored_bytes = (self.restored / name).read_bytes()
            self.assertEqual(hashlib.sha256(restored_bytes).hexdigest(), manifest["sha256"][name])
        self.assertEqual((self.restored / PROJECTION_KEY).read_bytes(), source[PROJECTION_KEY])
        for directory in (self.snapshot, self.restored):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for path in directory.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        reopened = SQLiteRepository(self.restored / DATABASE)
        with reopened.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN_ID), 1)
            events = tx.events(CAMPAIGN_ID)
            self.assertEqual(len(events), 1)
            self.assertIsNotNone(tx.receipt(CAMPAIGN_ID, events[0].receipt_id))
        self.assertEqual(CommandService(reopened).resolve(declaration, access), committed)
        with reopened.transaction() as tx:
            self.assertEqual(tx.campaign_revision(CAMPAIGN_ID), 1)

    def test_never_overwrites_existing_destination(self) -> None:
        self.snapshot.mkdir()
        with self.assertRaises(FileExistsError):
            backup_fixture(self.source, self.snapshot)
        self.assertEqual(list(self.snapshot.iterdir()), [])
        snapshot = self.root / "new-snapshot"
        backup_fixture(self.source, snapshot)
        self.restored.mkdir()
        sentinel = self.restored / DATABASE
        sentinel.write_bytes(b"preserve")
        with self.assertRaises(FileExistsError):
            restore_fixture(snapshot, self.restored)
        self.assertEqual(list(self.restored.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_corrupted_database_or_key_does_not_create_destination(self) -> None:
        for name in FILES:
            with self.subTest(name=name):
                snapshot = self.root / (name + "-snapshot")
                backup_fixture(self.source, snapshot)
                file = snapshot / name
                with file.open("ab") as output:
                    output.write(b"\0")
                with self.assertRaisesRegex(BackupError, "checksum mismatch"):
                    restore_fixture(snapshot, self.restored)
                self.assertFalse(self.restored.exists())

    def test_rejects_invalid_manifest_and_out_of_scope_campaign(self) -> None:
        backup_fixture(self.source, self.snapshot)
        (self.snapshot / MANIFEST).write_text('{"version":1,"sha256":{"../key":"invalid"}}')
        with self.assertRaisesRegex(BackupError, "invalid fixture backup manifest"):
            restore_fixture(self.snapshot, self.restored)
        self.assertFalse(self.restored.exists())

        with self.repository.transaction() as tx:
            tx.create_campaign("outside-synthetic-fixture")
        with self.assertRaisesRegex(BackupError, "exactly the synthetic"):
            backup_fixture(self.source, self.restored)
        self.assertFalse(self.restored.exists())

    def test_cli_roundtrip_and_sanitized_failure(self) -> None:
        for operation, source, target in (
            ("backup", self.source, self.snapshot),
            ("restore", self.snapshot, self.restored),
        ):
            with patch("sys.argv", ["staging_backup", operation, str(source), str(target)]):
                self.assertEqual(main(), 0)
        error = StringIO()
        with patch("sys.argv", ["staging_backup", "restore", str(self.snapshot), str(self.restored)]):
            with redirect_stderr(error):
                self.assertEqual(main(), 1)
        self.assertEqual(error.getvalue(), "Could not restore the synthetic staging fixture\n")
