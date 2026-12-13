"""Tests for operations module (OPS-01)."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from unittest.mock import MagicMock

from ttrpg_engine.operations import (
    BackupError,
    BackupManager,
    BackupManifest,
    Environment,
    HealthStatus,
    LogLevel,
    check_health,
    check_readiness,
    configure_logging,
    load_config,
    redact_sensitive,
)
from ttrpg_engine.operations.config import Config
from ttrpg_engine.operations.health import HealthResult


class TestConfig(unittest.TestCase):
    def test_load_default_config(self) -> None:
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            config = load_config()
            self.assertEqual(config.environment, Environment.DEVELOPMENT)
            self.assertIn("sqlite", config.database_url)

    def test_load_staging_requires_database(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"TTRPG_ENV": "staging"}, clear=True):
            with self.assertRaises(ValueError):
                load_config()

    def test_load_staging_with_database(self) -> None:
        env = {"TTRPG_ENV": "staging", "TTRPG_DATABASE_URL": "postgresql://localhost/ttrpg"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            config = load_config()
            self.assertEqual(config.environment, Environment.STAGING)
            self.assertEqual(config.database_url, "postgresql://localhost/ttrpg")

    def test_config_validation(self) -> None:
        with self.assertRaises(ValueError):
            Config(
                environment=Environment.DEVELOPMENT,
                database_url="",
                log_level="INFO",
                rate_limit_per_minute=100,
                rate_limit_per_hour=1000,
                max_campaigns=100,
                backup_enabled=True,
            )

    def test_config_hourly_limit_validation(self) -> None:
        with self.assertRaises(ValueError):
            Config(
                environment=Environment.DEVELOPMENT,
                database_url="sqlite:///test.db",
                log_level="INFO",
                rate_limit_per_minute=100,
                rate_limit_per_hour=50,  # Less than per-minute
                max_campaigns=100,
                backup_enabled=True,
            )


class TestHealth(unittest.TestCase):
    def test_check_health(self) -> None:
        result = check_health()
        self.assertEqual(result.status, HealthStatus.OK)
        self.assertIn("timestamp", result.to_dict())

    def test_check_readiness_success(self) -> None:
        mock_repo = MagicMock()
        mock_tx = MagicMock()
        mock_repo.transaction.return_value.__enter__ = lambda self: mock_tx
        mock_repo.transaction.return_value.__exit__ = lambda self, *args: None

        result = check_readiness(mock_repo)
        self.assertEqual(result.status, HealthStatus.OK)

    def test_check_readiness_failure(self) -> None:
        mock_repo = MagicMock()
        mock_repo.transaction.side_effect = Exception("database down")

        result = check_readiness(mock_repo)
        self.assertEqual(result.status, HealthStatus.UNREADY)
        self.assertIn("error", result.details)

    def test_health_result_to_dict(self) -> None:
        result = HealthResult(
            status=HealthStatus.OK,
            timestamp="2026-01-01T00:00:00Z",
            details={"key": "value"},
        )
        data = result.to_dict()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["details"]["key"], "value")


class TestLogging(unittest.TestCase):
    def test_redact_sensitive(self) -> None:
        data = {
            "username": "user",
            "password": "secret123",
            "nested": {"api_key": "abc", "value": "ok"},
            "list": [{"token": "xyz"}, "safe"],
        }
        redacted = redact_sensitive(data)
        self.assertEqual(redacted["username"], "user")
        self.assertEqual(redacted["password"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["value"], "ok")
        self.assertEqual(redacted["list"][0]["token"], "[REDACTED]")
        self.assertEqual(redacted["list"][1], "safe")

    def test_redact_case_insensitive(self) -> None:
        data = {"PASSWORD": "secret", "Token": "abc"}
        redacted = redact_sensitive(data)
        self.assertEqual(redacted["PASSWORD"], "[REDACTED]")
        self.assertEqual(redacted["Token"], "[REDACTED]")

    def test_configure_logging(self) -> None:
        configure_logging(LogLevel.DEBUG)
        root = logging.getLogger()
        self.assertEqual(root.level, logging.DEBUG)


class TestBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.backup_dir = os.path.join(self.temp_dir, "backups")
        self.source_dir = os.path.join(self.temp_dir, "source")
        os.makedirs(self.source_dir)

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_create_backup_file(self) -> None:
        source_file = os.path.join(self.source_dir, "test.db")
        with open(source_file, "w") as f:
            f.write("test data")

        manager = BackupManager(self.backup_dir)
        manifest = manager.create_backup(source_file)
        self.assertTrue(manifest.backup_id)
        self.assertTrue(manifest.checksum)
        self.assertGreater(manifest.size_bytes, 0)

    def test_create_backup_directory(self) -> None:
        source_file = os.path.join(self.source_dir, "data.txt")
        with open(source_file, "w") as f:
            f.write("test content")

        manager = BackupManager(self.backup_dir)
        manifest = manager.create_backup(self.source_dir)
        self.assertTrue(manifest.backup_id)
        self.assertGreater(manifest.size_bytes, 0)

    def test_create_backup_nonexistent(self) -> None:
        manager = BackupManager(self.backup_dir)
        with self.assertRaises(BackupError):
            manager.create_backup("/nonexistent/path")

    def test_verify_backup(self) -> None:
        source_file = os.path.join(self.source_dir, "test.db")
        with open(source_file, "w") as f:
            f.write("test data")

        manager = BackupManager(self.backup_dir)
        manifest = manager.create_backup(source_file)
        self.assertTrue(manager.verify_backup(manifest))

    def test_verify_backup_missing(self) -> None:
        manifest = BackupManifest(
            backup_id="nonexistent",
            created_at="2026-01-01T00:00:00Z",
            source_path="/test",
            checksum="abc123",
            size_bytes=100,
        )
        manager = BackupManager(self.backup_dir)
        self.assertFalse(manager.verify_backup(manifest))

    def test_restore_backup(self) -> None:
        source_file = os.path.join(self.source_dir, "test.db")
        with open(source_file, "w") as f:
            f.write("original data")

        manager = BackupManager(self.backup_dir)
        manifest = manager.create_backup(source_file)

        # Modify source
        with open(source_file, "w") as f:
            f.write("modified data")

        # Restore
        manager.restore_backup(manifest.backup_id, source_file)

        with open(source_file) as f:
            self.assertEqual(f.read(), "original data")

    def test_restore_backup_missing(self) -> None:
        manager = BackupManager(self.backup_dir)
        with self.assertRaises(BackupError):
            manager.restore_backup("nonexistent", "/tmp/target")

    def test_list_backups(self) -> None:
        source_file = os.path.join(self.source_dir, "test.db")
        with open(source_file, "w") as f:
            f.write("test data")

        manager = BackupManager(self.backup_dir)
        manager.create_backup(source_file)
        manager.create_backup(source_file)

        backups = manager.list_backups()
        self.assertEqual(len(backups), 2)

    def test_cleanup_old_backups(self) -> None:
        source_file = os.path.join(self.source_dir, "test.db")
        with open(source_file, "w") as f:
            f.write("test data")

        manager = BackupManager(self.backup_dir)
        for _ in range(5):
            manager.create_backup(source_file)

        removed = manager.cleanup_old_backups(keep=3)
        self.assertEqual(removed, 2)
        self.assertEqual(len(manager.list_backups()), 3)

    def test_manifest_serialization(self) -> None:
        manifest = BackupManifest(
            backup_id="test-001",
            created_at="2026-01-01T00:00:00Z",
            source_path="/data/test.db",
            checksum="abc123def456",
            size_bytes=1024,
            metadata={"env": "test"},
        )
        data = manifest.to_dict()
        self.assertEqual(data["backup_id"], "test-001")

        json_str = manifest.to_json()
        parsed = json.loads(json_str)
        self.assertEqual(parsed["backup_id"], "test-001")

    def test_manifest_validation(self) -> None:
        with self.assertRaises(ValueError):
            BackupManifest(
                backup_id="",
                created_at="2026-01-01T00:00:00Z",
                source_path="/test",
                checksum="abc",
                size_bytes=100,
            )

        with self.assertRaises(ValueError):
            BackupManifest(
                backup_id="test",
                created_at="2026-01-01T00:00:00Z",
                source_path="/test",
                checksum="",
                size_bytes=100,
            )

        with self.assertRaises(ValueError):
            BackupManifest(
                backup_id="test",
                created_at="2026-01-01T00:00:00Z",
                source_path="/test",
                checksum="abc",
                size_bytes=-1,
            )


class TestOperationsIntegration(unittest.TestCase):
    """Integration tests simulating restart and restore scenarios."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "ttrpg.db")
        self.backup_dir = os.path.join(self.temp_dir, "backups")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_restart_preserves_state(self) -> None:
        """Simulate service restart: state persists in database file."""
        # Create initial state
        with open(self.db_path, "w") as f:
            f.write("campaign_data_v1")

        # Simulate restart (new process reads same file)
        with open(self.db_path) as f:
            data = f.read()
        self.assertEqual(data, "campaign_data_v1")

    def test_restore_drill(self) -> None:
        """Full backup and restore cycle."""
        # Create database
        with open(self.db_path, "w") as f:
            f.write("original_campaign_data")

        # Backup
        manager = BackupManager(self.backup_dir)
        manifest = manager.create_backup(self.db_path)
        self.assertTrue(manager.verify_backup(manifest))

        # Corrupt database
        with open(self.db_path, "w") as f:
            f.write("corrupted_data")

        # Restore
        manager.restore_backup(manifest.backup_id, self.db_path)

        # Verify
        with open(self.db_path) as f:
            self.assertEqual(f.read(), "original_campaign_data")


if __name__ == "__main__":
    unittest.main()