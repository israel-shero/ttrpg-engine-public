"""Backup and restore utilities for ttrpg-engine."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path


class BackupError(ValueError):
    """Raised for backup/restore failures."""


@dataclass(frozen=True, slots=True)
class BackupManifest:
    """Manifest describing a backup snapshot."""

    backup_id: str
    created_at: str
    source_path: str
    checksum: str
    size_bytes: int
    metadata: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.backup_id.strip():
            raise ValueError("backup_id is required")
        if not self.checksum:
            raise ValueError("checksum is required")
        if self.size_bytes < 0:
            raise ValueError("size_bytes must be non-negative")

    def to_dict(self) -> dict[str, str | int]:
        return {
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "source_path": self.source_path,
            "checksum": self.checksum,
            "size_bytes": self.size_bytes,
            "metadata": json.dumps(self.metadata, sort_keys=True),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)


class BackupManager:
    """Manages backup creation and restoration."""

    def __init__(self, backup_dir: str | Path) -> None:
        self._backup_dir = Path(backup_dir)
        self._backup_dir.mkdir(parents=True, exist_ok=True)

    def create_backup(self, source: str | Path, metadata: dict[str, str] | None = None) -> BackupManifest:
        """Create a backup of the source file/directory."""
        source_path = Path(source)
        if not source_path.exists():
            raise BackupError(f"source does not exist: {source}")

        import uuid
        backup_id = f"{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        dest = self._backup_dir / backup_id

        if source_path.is_file():
            shutil.copy2(source_path, dest)
            size = dest.stat().st_size
        else:
            shutil.copytree(source_path, dest)
            size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())

        checksum = self._compute_checksum(dest)
        return BackupManifest(
            backup_id=backup_id,
            created_at=datetime.now(UTC).isoformat(),
            source_path=str(source_path),
            checksum=checksum,
            size_bytes=size,
            metadata=metadata or {},
        )

    def _compute_checksum(self, path: Path) -> str:
        """Compute SHA-256 checksum of a file or directory."""
        if path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()
        h = hashlib.sha256()
        for f in sorted(path.rglob("*")):
            if f.is_file():
                h.update(f.read_bytes())
        return h.hexdigest()

    def verify_backup(self, manifest: BackupManifest) -> bool:
        """Verify a backup matches its manifest checksum."""
        backup_path = self._backup_dir / manifest.backup_id
        if not backup_path.exists():
            return False
        return self._compute_checksum(backup_path) == manifest.checksum

    def restore_backup(self, backup_id: str, target: str | Path) -> None:
        """Restore a backup to the target path."""
        backup_path = self._backup_dir / backup_id
        if not backup_path.exists():
            raise BackupError(f"backup not found: {backup_id}")

        target_path = Path(target)
        if target_path.exists():
            if target_path.is_file():
                target_path.unlink()
            else:
                shutil.rmtree(target_path)

        if backup_path.is_file():
            shutil.copy2(backup_path, target_path)
        else:
            shutil.copytree(backup_path, target_path)

    def list_backups(self) -> list[BackupManifest]:
        """List all available backups."""
        manifests: list[BackupManifest] = []
        for entry in sorted(self._backup_dir.iterdir()):
            if entry.is_dir():
                checksum = self._compute_checksum(entry)
                size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                manifests.append(BackupManifest(
                    backup_id=entry.name,
                    created_at=datetime.fromtimestamp(entry.stat().st_mtime, UTC).isoformat(),
                    source_path="",
                    checksum=checksum,
                    size_bytes=size,
                ))
            elif entry.is_file():
                checksum = self._compute_checksum(entry)
                manifests.append(BackupManifest(
                    backup_id=entry.name,
                    created_at=datetime.fromtimestamp(entry.stat().st_mtime, UTC).isoformat(),
                    source_path="",
                    checksum=checksum,
                    size_bytes=entry.stat().st_size,
                ))
        return manifests

    def cleanup_old_backups(self, keep: int = 7) -> int:
        """Remove old backups, keeping the most recent N."""
        backups = self.list_backups()
        removed = 0
        for backup in backups[:-keep] if keep > 0 else backups:
            backup_path = self._backup_dir / backup.backup_id
            if backup_path.is_dir():
                shutil.rmtree(backup_path)
            else:
                backup_path.unlink()
            removed += 1
        return removed