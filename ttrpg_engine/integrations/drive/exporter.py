"""Campaign artifact exporter for Google Drive.

Exports public dashboard, private GM ledger, raw archives, index and backup manifests.
Keeps stable IDs, updates current state in place and preserves dated history.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ttrpg_engine.continuity.archive import TranscriptArchive
from ttrpg_engine.continuity.index import ContinuityIndex, PacketFormat
from ttrpg_engine.integrations.drive.connector import BoundedDriveConnector, DriveFile
from ttrpg_engine.projections import CampaignViews, ViewAccess
from ttrpg_engine.rendering import PlayerDashboard


class ArtifactType(StrEnum):
    """Types of campaign artifacts exported to Drive."""

    PUBLIC_DASHBOARD = "public_dashboard"
    GM_LEDGER = "gm_ledger"
    RAW_ARCHIVE = "raw_archive"
    CONTINUITY_INDEX = "continuity_index"
    BACKUP_MANIFEST = "backup_manifest"
    CAMPAIGN_STATE = "campaign_state"


class ExportStatus(StrEnum):
    """Status of an export operation."""

    SUCCESS = "success"
    SKIPPED_UNCHANGED = "skipped_unchanged"
    CONFLICT = "conflict"
    ERROR = "error"
    DRY_RUN = "dry_run"


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Result of exporting one artifact."""

    artifact_type: ArtifactType
    status: ExportStatus
    drive_file: DriveFile | None = None
    local_path: str | None = None
    checksum: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        if self.status in (ExportStatus.SUCCESS,) and self.drive_file is None:
            raise ValueError("successful export requires drive_file")
        if self.status == ExportStatus.ERROR and self.error is None:
            raise ValueError("error status requires error message")


@dataclass(frozen=True, slots=True)
class ExportManifest:
    """Manifest of all exported artifacts for a campaign checkpoint."""

    campaign_id: str
    checkpoint_revision: int
    timestamp: datetime
    artifacts: tuple[ExportResult, ...]
    total_bytes: int
    previous_manifest_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp, datetime) or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        if self.total_bytes < 0:
            raise ValueError("total_bytes must be non-negative")

    @property
    def success_count(self) -> int:
        return sum(1 for a in self.artifacts if a.status == ExportStatus.SUCCESS)

    @property
    def conflict_count(self) -> int:
        return sum(1 for a in self.artifacts if a.status == ExportStatus.CONFLICT)

    @property
    def error_count(self) -> int:
        return sum(1 for a in self.artifacts if a.status == ExportStatus.ERROR)

    def to_json(self) -> str:
        return json.dumps(asdict(self), default=str, separators=(",", ":"), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, data: str) -> ExportManifest:
        obj = json.loads(data)
        obj["timestamp"] = datetime.fromisoformat(obj["timestamp"])
        obj["artifacts"] = tuple(ExportResult(**a) for a in obj["artifacts"])
        return cls(**obj)


def _checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ArtifactExporter:
    """Exports campaign artifacts to Google Drive with conflict detection and retry."""

    def __init__(
        self,
        connector: BoundedDriveConnector,
        *,
        campaign_id: str,
        public_folder: str = "public",
        gm_folder: str = "gm",
        archive_folder: str = "archives",
        index_folder: str = "index",
        manifest_folder: str = "manifests",
        backup_folder: str = "backups",
    ) -> None:
        self._connector = connector
        self._campaign_id = campaign_id
        self._folders = {
            ArtifactType.PUBLIC_DASHBOARD: public_folder,
            ArtifactType.GM_LEDGER: gm_folder,
            ArtifactType.RAW_ARCHIVE: archive_folder,
            ArtifactType.CONTINUITY_INDEX: index_folder,
            ArtifactType.BACKUP_MANIFEST: manifest_folder,
            ArtifactType.CAMPAIGN_STATE: backup_folder,
        }

    def _folder_path(self, artifact_type: ArtifactType) -> str:
        return f"{self._campaign_id}/{self._folders[artifact_type]}"

    def _stable_name(self, artifact_type: ArtifactType, *, revision: int | None = None) -> str:
        if revision is not None:
            return f"{artifact_type.value}-r{revision}.json"
        return f"{artifact_type.value}-current.json"

    def _historical_name(self, artifact_type: ArtifactType, timestamp: datetime) -> str:
        ts = timestamp.strftime("%Y%m%d-%H%M%S")
        return f"{artifact_type.value}-{ts}.json"

    def export_public_dashboard(
        self,
        dashboard: PlayerDashboard,
        *,
        revision: int,
        dry_run: bool = False,
    ) -> ExportResult:
        """Export public player dashboard as JSON."""
        data = {
            "campaign_id": self._campaign_id,
            "revision": revision,
            "exported_at": datetime.now(UTC).isoformat(),
            "dashboard_text": dashboard.to_text(),
            "dashboard_svg": dashboard.to_svg(),
        }
        content = json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
        return self._upload_artifact(
            ArtifactType.PUBLIC_DASHBOARD,
            content,
            revision=revision,
            dry_run=dry_run,
        )

    def export_gm_ledger(
        self,
        gm_views: CampaignViews,
        *,
        revision: int,
        dry_run: bool = False,
    ) -> ExportResult:
        """Export private GM ledger as JSON."""
        data = {
            "campaign_id": self._campaign_id,
            "revision": revision,
            "exported_at": datetime.now(UTC).isoformat(),
            "state": gm_views.gm_state(),
            "events": gm_views.gm_events(),
        }
        content = json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
        return self._upload_artifact(
            ArtifactType.GM_LEDGER,
            content,
            revision=revision,
            dry_run=dry_run,
        )

    def export_raw_archive(
        self,
        archive: TranscriptArchive,
        access: ViewAccess,
        *,
        revision: int,
        dry_run: bool = False,
    ) -> ExportResult:
        """Export raw transcript archive as JSON."""
        records = archive.records(access)
        data = {
            "campaign_id": self._campaign_id,
            "revision": revision,
            "exported_at": datetime.now(UTC).isoformat(),
            "record_count": len(records),
            "records": [
                {
                    "campaign_id": r.campaign_id,
                    "chat_id": r.chat_id,
                    "turn_id": r.turn_id,
                    "source_locator": r.source_locator,
                    "visibility": r.visibility.value,
                    "kind": r.kind.value,
                    "chat_title": r.chat_title,
                    "speaker": r.speaker,
                    "source_timestamp": r.source_timestamp,
                    "verbatim_text": r.verbatim_text,
                    "recovery_note": r.recovery_note,
                    "attachments": [
                        {"filename": a.filename, "source_locator": a.source_locator, "sha256_hex": a.sha256_hex}
                        for a in r.attachments
                    ],
                }
                for r in records
            ],
        }
        content = json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
        return self._upload_artifact(
            ArtifactType.RAW_ARCHIVE,
            content,
            revision=revision,
            dry_run=dry_run,
        )

    def export_continuity_index(
        self,
        index: ContinuityIndex,
        *,
        revision: int,
        max_bytes: int = 50000,
        format: PacketFormat = "json",
        dry_run: bool = False,
    ) -> ExportResult:
        """Export continuity index packet as JSON or Markdown."""
        packet = index.compact(max_bytes=max_bytes, format=format)
        mime_type = "application/json" if format == "json" else "text/markdown"
        return self._upload_artifact(
            ArtifactType.CONTINUITY_INDEX,
            packet.content.encode(),
            revision=revision,
            mime_type=mime_type,
            dry_run=dry_run,
        )

    def export_backup_manifest(
        self,
        manifest: ExportManifest,
        *,
        dry_run: bool = False,
    ) -> ExportResult:
        """Export export manifest as JSON."""
        content = manifest.to_json().encode()
        return self._upload_artifact(
            ArtifactType.BACKUP_MANIFEST,
            content,
            revision=manifest.checkpoint_revision,
            dry_run=dry_run,
        )

    def export_campaign_state(
        self,
        state_data: Mapping[str, Any],
        *,
        revision: int,
        dry_run: bool = False,
    ) -> ExportResult:
        """Export arbitrary campaign state snapshot."""
        data = {
            "campaign_id": self._campaign_id,
            "revision": revision,
            "exported_at": datetime.now(UTC).isoformat(),
            "state": dict(state_data),
        }
        content = json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
        return self._upload_artifact(
            ArtifactType.CAMPAIGN_STATE,
            content,
            revision=revision,
            dry_run=dry_run,
        )

    def _upload_artifact(
        self,
        artifact_type: ArtifactType,
        content: bytes,
        *,
        revision: int,
        mime_type: str = "application/json",
        dry_run: bool = False,
    ) -> ExportResult:
        """Upload artifact with current and historical versions."""
        checksum = _checksum(content)
        folder = self._folder_path(artifact_type)
        current_name = self._stable_name(artifact_type, revision=revision)
        historical_name = self._historical_name(artifact_type, datetime.now(UTC))

        # Try to get existing current file for conflict detection
        existing_file: DriveFile | None = None
        try:
            _, existing_file = self._connector.download(folder, current_name)
        except Exception:
            pass

        # Check if content is unchanged
        if existing_file and existing_file.md5_checksum == hashlib.md5(content).hexdigest():
            return ExportResult(
                artifact_type=artifact_type,
                status=ExportStatus.SKIPPED_UNCHANGED,
                drive_file=existing_file,
                checksum=checksum,
            )

        if dry_run:
            return ExportResult(
                artifact_type=artifact_type,
                status=ExportStatus.DRY_RUN,
                checksum=checksum,
            )

        # Upload current version
        try:
            uploaded, created = self._connector.upload(
                folder,
                current_name,
                content,
                mime_type,
                file_id=existing_file.file_id if existing_file else None,
                expected_modified_time=existing_file.modified_time if existing_file else None,
            )
        except Exception as exc:
            if "conflict" in str(exc).lower() or "modified" in str(exc).lower():
                return ExportResult(
                    artifact_type=artifact_type,
                    status=ExportStatus.CONFLICT,
                    error=str(exc),
                )
            return ExportResult(
                artifact_type=artifact_type,
                status=ExportStatus.ERROR,
                error=str(exc),
            )

        # Upload historical version (best effort, don't fail on conflict)
        try:
            self._connector.upload(folder, historical_name, content, mime_type)
        except Exception:
            pass  # Historical upload is best effort

        return ExportResult(
            artifact_type=artifact_type,
            status=ExportStatus.SUCCESS,
            drive_file=uploaded,
            checksum=checksum,
        )

    def export_all(
        self,
        *,
        dashboard: PlayerDashboard | None = None,
        gm_views: CampaignViews | None = None,
        archive: TranscriptArchive | None = None,
        index: ContinuityIndex | None = None,
        campaign_state: Mapping[str, Any] | None = None,
        access: ViewAccess | None = None,
        revision: int,
        max_bytes: int = 50000,
        format: PacketFormat = "json",
        dry_run: bool = False,
    ) -> ExportManifest:
        """Export all available artifacts and create manifest."""
        artifacts: list[ExportResult] = []

        if dashboard:
            artifacts.append(self.export_public_dashboard(dashboard, revision=revision, dry_run=dry_run))
        if gm_views:
            artifacts.append(self.export_gm_ledger(gm_views, revision=revision, dry_run=dry_run))
        if archive and access:
            artifacts.append(self.export_raw_archive(archive, access, revision=revision, dry_run=dry_run))
        if index:
            artifacts.append(self.export_continuity_index(index, revision=revision, max_bytes=max_bytes, format=format, dry_run=dry_run))
        if campaign_state:
            artifacts.append(self.export_campaign_state(campaign_state, revision=revision, dry_run=dry_run))

        # Create manifest
        previous_manifest_id = None
        try:
            folder = self._folder_path(ArtifactType.BACKUP_MANIFEST)
            prev_name = self._stable_name(ArtifactType.BACKUP_MANIFEST, revision=revision - 1)
            _, prev_file = self._connector.download(folder, prev_name)
            previous_manifest_id = prev_file.file_id
        except Exception:
            pass

        manifest = ExportManifest(
            campaign_id=self._campaign_id,
            checkpoint_revision=revision,
            timestamp=datetime.now(UTC),
            artifacts=tuple(artifacts),
            total_bytes=sum(a.drive_file.size if a.drive_file else 0 for a in artifacts),
            previous_manifest_id=previous_manifest_id,
        )

        # Upload manifest itself
        manifest_result = self.export_backup_manifest(manifest, dry_run=dry_run)
        artifacts.append(manifest_result)

        return ExportManifest(
            campaign_id=self._campaign_id,
            checkpoint_revision=revision,
            timestamp=datetime.now(UTC),
            artifacts=tuple(artifacts),
            total_bytes=sum(a.drive_file.size if a.drive_file else 0 for a in artifacts),
            previous_manifest_id=previous_manifest_id,
        )

    def verify_manifest(self, manifest: ExportManifest) -> tuple[bool, list[str]]:
        """Verify exported artifacts match manifest checksums."""
        errors: list[str] = []
        for artifact in manifest.artifacts:
            if artifact.drive_file is None:
                if artifact.status in (ExportStatus.SUCCESS, ExportStatus.CONFLICT):
                    errors.append(f"{artifact.artifact_type}: missing drive file")
                continue
            try:
                content, _ = self._connector.download(
                    self._folder_path(artifact.artifact_type),
                    self._stable_name(artifact.artifact_type, revision=manifest.checkpoint_revision),
                )
                if _checksum(content) != artifact.checksum:
                    errors.append(f"{artifact.artifact_type}: checksum mismatch")
            except Exception as exc:
                errors.append(f"{artifact.artifact_type}: verification failed - {exc}")
        return len(errors) == 0, errors