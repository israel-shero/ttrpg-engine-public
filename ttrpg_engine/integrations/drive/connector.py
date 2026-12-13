"""Bounded Google Drive connector with retry and conflict handling.

Separates credential management from transport. Uses mock connector for tests.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

MAX_FILE_BYTES = 10 * 1024 * 1024


class DriveError(Exception):
    """Base error for Drive operations."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class DriveConflictError(DriveError):
    """Remote file was modified since last read."""

    def __init__(self, file_id: str) -> None:
        super().__init__(f"Drive file {file_id} has been modified externally", retryable=True)
        self.file_id = file_id


class DriveNotFoundError(DriveError):
    """Requested file or folder does not exist."""

    def __init__(self, resource_id: str) -> None:
        super().__init__(f"Drive resource not found: {resource_id}", retryable=False)
        self.resource_id = resource_id


class DriveQuotaError(DriveError):
    """Storage quota exceeded."""

    def __init__(self) -> None:
        super().__init__("Drive storage quota exceeded", retryable=False)


@dataclass(frozen=True, slots=True)
class DriveCredentials:
    """Server-configured reference to Drive credentials resolved only by the driver."""

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)

    def __post_init__(self) -> None:
        for name, value in (
            ("client_id", self.client_id),
            ("client_secret", self.client_secret),
            ("refresh_token", self.refresh_token),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} is required")


@dataclass(frozen=True, slots=True)
class DriveFile:
    """Drive file metadata."""

    file_id: str
    name: str
    mime_type: str
    modified_time: datetime
    size: int
    md5_checksum: str | None = None
    parent_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.file_id.strip():
            raise ValueError("file_id is required")
        if not self.name.strip():
            raise ValueError("name is required")
        if self.size < 0:
            raise ValueError("size must be non-negative")


class DriveDriver(Protocol):
    """Abstract transport for Drive operations. Implementations handle auth."""

    def list_files(self, folder_id: str, *, page_token: str | None = None) -> tuple[list[DriveFile], str | None]:
        """List files in a folder. Returns (files, next_page_token)."""
        ...

    def get_file(self, file_id: str) -> DriveFile:
        """Get file metadata."""
        ...

    def download_file(self, file_id: str) -> bytes:
        """Download file content."""
        ...

    def upload_file(
        self,
        folder_id: str,
        name: str,
        content: bytes,
        mime_type: str,
        *,
        file_id: str | None = None,
        expected_modified_time: datetime | None = None,
    ) -> DriveFile:
        """Upload or update a file. If file_id provided, updates existing file.
        If expected_modified_time provided, fails if remote file was modified.
        """
        ...

    def create_folder(self, parent_id: str, name: str) -> DriveFile:
        """Create a folder. Returns the folder metadata."""
        ...

    def delete_file(self, file_id: str) -> None:
        """Delete a file."""
        ...


@dataclass(frozen=True, slots=True)
class DriveLimits:
    """Retry and size limits for Drive operations."""

    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    timeout: float = 30.0
    max_file_bytes: int = MAX_FILE_BYTES

    def __post_init__(self) -> None:
        if not (1 <= self.max_attempts <= 5):
            raise ValueError("max_attempts must be 1-5")
        if not (0 < self.base_delay <= self.max_delay <= 300):
            raise ValueError("invalid delay bounds")
        if not (0 < self.timeout <= 300):
            raise ValueError("timeout must be 1-300 seconds")
        if not (0 < self.max_file_bytes <= MAX_FILE_BYTES):
            raise ValueError(f"max_file_bytes must be 1-{MAX_FILE_BYTES}")


class BoundedDriveConnector:
    """Google Drive connector with retry, conflict detection, and size limits."""

    def __init__(
        self,
        driver: DriveDriver,
        *,
        root_folder_id: str,
        limits: DriveLimits = DriveLimits(),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._driver = driver
        self._root_folder_id = root_folder_id
        self._limits = limits
        self._monotonic = monotonic
        self._sleep = sleep

    def _retry(self, operation: Callable[[], Any], *, retryable_exceptions: tuple[type[Exception], ...] = (DriveError,)) -> Any:
        """Execute with exponential backoff for retryable errors."""
        last_error: Exception | None = None
        for attempt in range(self._limits.max_attempts):
            try:
                return operation()
            except retryable_exceptions as exc:
                last_error = exc
                if not getattr(exc, "retryable", False) or attempt == self._limits.max_attempts - 1:
                    raise
                delay = min(self._limits.base_delay * (2**attempt), self._limits.max_delay)
                self._sleep(delay)
        if last_error is not None:
            raise last_error
        raise RuntimeError("unreachable")

    def ensure_folder(self, path: str) -> str:
        """Ensure a folder path exists under root. Returns folder_id."""
        folder_id = self._root_folder_id
        for part in path.strip("/").split("/"):
            if not part:
                continue
            # List existing folders
            files, _ = self._retry(lambda: self._driver.list_files(folder_id))
            existing = next((f for f in files if f.name == part and f.mime_type == "application/vnd.google-apps.folder"), None)
            if existing:
                folder_id = existing.file_id
            else:
                folder = self._retry(lambda: self._driver.create_folder(folder_id, part))
                folder_id = folder.file_id
        return folder_id

    def upload(
        self,
        folder_path: str,
        name: str,
        content: bytes,
        mime_type: str = "application/json",
        *,
        file_id: str | None = None,
        expected_modified_time: datetime | None = None,
        dry_run: bool = False,
    ) -> tuple[DriveFile | None, bool]:
        """Upload file to folder. Returns (file_metadata, created_new).
        If dry_run, returns (None, False) without uploading.
        """
        if len(content) > self._limits.max_file_bytes:
            raise DriveError(f"file size {len(content)} exceeds limit {self._limits.max_file_bytes}")

        if dry_run:
            return None, False

        folder_id = self.ensure_folder(folder_path)
        uploaded = self._retry(
            lambda: self._driver.upload_file(
                folder_id, name, content, mime_type,
                file_id=file_id, expected_modified_time=expected_modified_time,
            )
        )
        return uploaded, file_id is None

    def download(self, folder_path: str, name: str) -> tuple[bytes, DriveFile]:
        """Download file by folder path and name."""
        folder_id = self.ensure_folder(folder_path)
        files, _ = self._retry(lambda: self._driver.list_files(folder_id))
        target = next((f for f in files if f.name == name), None)
        if target is None:
            raise DriveNotFoundError(f"{folder_path}/{name}")
        content = self._retry(lambda: self._driver.download_file(target.file_id))
        return content, target

    def list(self, folder_path: str) -> list[DriveFile]:
        """List files in folder."""
        folder_id = self.ensure_folder(folder_path)
        files, _ = self._retry(lambda: self._driver.list_files(folder_id))
        return files

    def delete(self, folder_path: str, name: str) -> None:
        """Delete file by folder path and name."""
        folder_id = self.ensure_folder(folder_path)
        files, _ = self._retry(lambda: self._driver.list_files(folder_id))
        target = next((f for f in files if f.name == name), None)
        if target is None:
            raise DriveNotFoundError(f"{folder_path}/{name}")
        self._retry(lambda: self._driver.delete_file(target.file_id))


class MockDriveConnector(BoundedDriveConnector):
    """In-memory Drive connector for testing."""

    def __init__(self, root_folder_id: str = "root") -> None:
        self._files: dict[str, DriveFile] = {}
        self._folders: dict[str, str] = {root_folder_id: "/"}
        self._content: dict[str, bytes] = {}
        self._next_id = 1
        super().__init__(self._MockDriver(self), root_folder_id=root_folder_id)

    class _MockDriver(DriveDriver):
        def __init__(self, connector: MockDriveConnector) -> None:
            self._connector = connector

        def list_files(self, folder_id: str, *, page_token: str | None = None) -> tuple[list[DriveFile], str | None]:
            files = [f for f in self._connector._files.values() if folder_id in f.parent_ids]
            return files, None

        def get_file(self, file_id: str) -> DriveFile:
            if file_id not in self._connector._files:
                raise DriveNotFoundError(file_id)
            return self._connector._files[file_id]

        def download_file(self, file_id: str) -> bytes:
            if file_id not in self._connector._content:
                raise DriveNotFoundError(file_id)
            return self._connector._content[file_id]

        def upload_file(
            self,
            folder_id: str,
            name: str,
            content: bytes,
            mime_type: str,
            *,
            file_id: str | None = None,
            expected_modified_time: datetime | None = None,
        ) -> DriveFile:
            now = datetime.now(UTC)
            if file_id is not None:
                if file_id not in self._connector._files:
                    raise DriveNotFoundError(file_id)
                existing = self._connector._files[file_id]
                if expected_modified_time and existing.modified_time != expected_modified_time:
                    raise DriveConflictError(file_id)
                new_file = DriveFile(
                    file_id=file_id,
                    name=name,
                    mime_type=mime_type,
                    modified_time=now,
                    size=len(content),
                    md5_checksum=hashlib.md5(content).hexdigest(),
                    parent_ids=(folder_id,),
                )
                self._connector._files[file_id] = new_file
                self._connector._content[file_id] = content
                return new_file
            else:
                new_id = f"mock_{self._connector._next_id}"
                self._connector._next_id += 1
                new_file = DriveFile(
                    file_id=new_id,
                    name=name,
                    mime_type=mime_type,
                    modified_time=now,
                    size=len(content),
                    md5_checksum=hashlib.md5(content).hexdigest(),
                    parent_ids=(folder_id,),
                )
                self._connector._files[new_id] = new_file
                self._connector._content[new_id] = content
                return new_file

        def create_folder(self, parent_id: str, name: str) -> DriveFile:
            new_id = f"mock_folder_{self._connector._next_id}"
            self._connector._next_id += 1
            new_file = DriveFile(
                file_id=new_id,
                name=name,
                mime_type="application/vnd.google-apps.folder",
                modified_time=datetime.now(UTC),
                size=0,
                parent_ids=(parent_id,),
            )
            self._connector._files[new_id] = new_file
            self._connector._folders[new_id] = f"{self._connector._folders.get(parent_id, '/')}{name}/"
            return new_file

        def delete_file(self, file_id: str) -> None:
            if file_id in self._connector._files:
                del self._connector._files[file_id]
            if file_id in self._connector._content:
                del self._connector._content[file_id]