"""Snapshot and restore the local synthetic staging database and projection key."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from ttrpg_engine.integrations.mcp.__main__ import CAMPAIGN_ID
from ttrpg_engine.operations.backup import BackupError
from ttrpg_engine.storage.sqlite import SQLiteRepository, StorageError

DATABASE = "connectivity.sqlite3"
PROJECTION_KEY = "public-ids.key"
FILES = (DATABASE, PROJECTION_KEY)
MANIFEST = "manifest.json"
_MANIFEST_LIMIT = 1024


def _fixture_file(directory: Path, name: str) -> Path:
    path = directory / name
    if not path.is_file() or path.is_symlink():
        raise BackupError(f"expected regular fixture file: {name}")
    return path


def validate_fixture_database(path: Path) -> None:
    """Verify the input is the isolated fixture before opening it for writes."""
    # Inspect before constructing SQLiteRepository, which initializes an empty file.
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            campaigns = db.execute("SELECT id FROM campaigns LIMIT 2").fetchall()
    except sqlite3.Error as error:
        raise BackupError("invalid fixture database") from error
    if campaigns != [(CAMPAIGN_ID,)]:
        raise BackupError("database must contain exactly the synthetic connectivity campaign")


def _write_private(path: Path, source: BinaryIO) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as output:
        shutil.copyfileobj(source, output)
        output.flush()
        os.fsync(output.fileno())


def _copy_private(source: Path, target: Path) -> None:
    with source.open("rb") as contents:
        _write_private(target, contents)


def _checksum(path: Path) -> str:
    with path.open("rb") as contents:
        return hashlib.file_digest(contents, "sha256").hexdigest()


def _publish(staged: Path, target: Path) -> None:
    # Reserve an empty destination exclusively, then publish the complete directory.
    target.mkdir(mode=0o700)
    try:
        os.replace(staged, target)
    except OSError:
        target.rmdir()
        raise


def backup_fixture(source: Path, target: Path) -> None:
    """Create a private snapshot in a directory that did not already exist."""
    database = _fixture_file(source, DATABASE)
    key = _fixture_file(source, PROJECTION_KEY)
    validate_fixture_database(database)
    if key.stat().st_size != 32:
        raise BackupError("invalid fixture projection key")
    with TemporaryDirectory(dir=target.parent) as staging:
        staged = Path(staging)
        SQLiteRepository(database).backup(staged / DATABASE)
        validate_fixture_database(staged / DATABASE)
        _copy_private(key, staged / PROJECTION_KEY)
        if (staged / PROJECTION_KEY).stat().st_size != 32:
            raise BackupError("invalid fixture projection key")
        manifest = {"version": 1, "sha256": {name: _checksum(staged / name) for name in FILES}}
        encoded = (json.dumps(manifest, sort_keys=True) + "\n").encode()
        _write_private(staged / MANIFEST, BytesIO(encoded))
        _publish(staged, target)


def _read_checksums(snapshot: Path) -> dict[str, str]:
    manifest = _fixture_file(snapshot, MANIFEST)
    with manifest.open("rb") as source:
        raw = source.read(_MANIFEST_LIMIT + 1)
    if len(raw) > _MANIFEST_LIMIT:
        raise BackupError("invalid fixture backup manifest")
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise BackupError("invalid fixture backup manifest") from error
    if (not isinstance(record, dict) or record.keys() != {"version", "sha256"}
            or type(record["version"]) is not int or record["version"] != 1):
        raise BackupError("invalid fixture backup manifest")
    checksums = record.get("sha256")
    if not isinstance(checksums, dict) or checksums.keys() != set(FILES):
        raise BackupError("invalid fixture backup manifest")
    result: dict[str, str] = {}
    for name, digest in checksums.items():
        if not isinstance(digest, str) or re.fullmatch("[0-9a-f]{64}", digest) is None:
            raise BackupError("invalid fixture backup manifest")
        result[name] = digest
    return result


def restore_fixture(snapshot: Path, target: Path) -> None:
    """Verify and restore both fixture files into a fresh private directory."""
    checksums = _read_checksums(snapshot)
    with TemporaryDirectory(dir=target.parent) as staging:
        staged = Path(staging)
        for name in FILES:
            _copy_private(_fixture_file(snapshot, name), staged / name)
            if _checksum(staged / name) != checksums[name]:
                raise BackupError(f"fixture backup checksum mismatch: {name}")
        validate_fixture_database(staged / DATABASE)
        SQLiteRepository(staged / DATABASE)
        if (staged / PROJECTION_KEY).stat().st_size != 32:
            raise BackupError("invalid fixture projection key")
        _publish(staged, target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "restore"))
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    operation = backup_fixture if args.operation == "backup" else restore_fixture
    try:
        operation(args.source, args.target)
    except (BackupError, OSError, sqlite3.Error, StorageError):
        print(f"Could not {args.operation} the synthetic staging fixture", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
