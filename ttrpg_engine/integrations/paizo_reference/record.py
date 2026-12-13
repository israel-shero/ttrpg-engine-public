"""Reference record models for Pathfinder and Starfinder sources."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from ttrpg_engine.integrations.paizo_reference.citation import Citation, SourceProvider
from ttrpg_engine.integrations.paizo_reference.license import LicenseType


class Edition(StrEnum):
    """Supported rules editions."""

    PF2E = "PF2e"
    SF2E = "SF2e"
    PF1E = "PF1e"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """Raw source record with provenance metadata."""

    record_id: str
    provider: SourceProvider
    title: str
    source_version: str
    license_type: LicenseType
    attribution: str
    edition: Edition
    content: str
    source_url: str | None = None
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not self.record_id.strip():
            raise ValueError("record_id is required")
        if not self.title.strip():
            raise ValueError("title is required")
        if not self.source_version.strip():
            raise ValueError("source_version is required")
        if not self.attribution.strip():
            raise ValueError("attribution is required")
        if not self.content.strip():
            raise ValueError("content is required")
        if self.edition == Edition.UNKNOWN:
            raise ValueError("edition must be specified, not unknown")
        if self.captured_at.utcoffset() is None:
            raise ValueError("captured_at must be timezone-aware")

        # Compute content hash if not provided
        if not self.content_hash:
            object.__setattr__(
                self,
                "content_hash",
                hashlib.sha256(self.content.encode()).hexdigest(),
            )

    def to_citation(self) -> Citation:
        """Convert to citation."""
        return Citation(
            provider=self.provider,
            record_id=self.record_id,
            title=self.title,
            source_version=self.source_version,
            attribution=self.attribution,
            url=self.source_url,
            edition=self.edition.value,
        )

    def to_dict(self) -> dict[str, str]:
        """Serialize to dictionary."""
        result = {
            "record_id": self.record_id,
            "provider": self.provider.value,
            "title": self.title,
            "source_version": self.source_version,
            "license_type": self.license_type.value,
            "attribution": self.attribution,
            "edition": self.edition.value,
            "content": self.content,
            "captured_at": self.captured_at.isoformat(),
            "content_hash": self.content_hash,
        }
        if self.source_url:
            result["source_url"] = self.source_url
        return result

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> SourceRecord:
        """Deserialize from dictionary."""
        captured_at = datetime.fromisoformat(data["captured_at"])
        return cls(
            record_id=data["record_id"],
            provider=SourceProvider(data["provider"]),
            title=data["title"],
            source_version=data["source_version"],
            license_type=LicenseType(data["license_type"]),
            attribution=data["attribution"],
            edition=Edition(data["edition"]),
            content=data["content"],
            source_url=data.get("source_url"),
            captured_at=captured_at,
            content_hash=data.get("content_hash", ""),
        )


@dataclass(frozen=True, slots=True)
class ReferenceRecord:
    """Processed reference record with validated license and citation."""

    source: SourceRecord
    citation: Citation
    is_reserved: bool = False

    def __post_init__(self) -> None:
        if self.source.edition != Edition(self.citation.edition):
            raise ValueError("citation edition must match source edition")
        if self.source.provider != self.citation.provider:
            raise ValueError("citation provider must match source provider")
        if self.source.record_id != self.citation.record_id:
            raise ValueError("citation record_id must match source record_id")

    def to_dict(self) -> dict[str, str]:
        """Serialize to dictionary."""
        result = self.source.to_dict()
        result["citation"] = json.dumps(self.citation.to_dict(), sort_keys=True)
        result["is_reserved"] = str(self.is_reserved).lower()
        return result