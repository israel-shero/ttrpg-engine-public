"""Citation building for Pathfinder and Starfinder reference sources."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class SourceProvider(StrEnum):
    """Reference source providers."""

    ARCHIVES_OF_NETHYS = "archives_of_nethys"
    PAIZO = "paizo"
    FOUNDRY_PF2E = "foundry_pf2e"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class Citation:
    """A stable citation to a reference source record."""

    provider: SourceProvider
    record_id: str
    title: str
    source_version: str
    attribution: str
    url: str | None = None
    edition: str = "PF2e"

    def __post_init__(self) -> None:
        if not self.record_id.strip():
            raise ValueError("record_id is required")
        if not self.title.strip():
            raise ValueError("title is required")
        if not self.source_version.strip():
            raise ValueError("source_version is required")
        if not self.attribution.strip():
            raise ValueError("attribution is required")

    def to_text(self) -> str:
        """Render citation as human-readable text."""
        parts = [f"{self.title} ({self.source_version})"]
        if self.url:
            parts.append(self.url)
        parts.append(self.attribution)
        return " — ".join(parts)

    def to_dict(self) -> dict[str, str]:
        """Serialize to dictionary for JSON export."""
        result = {
            "provider": self.provider.value,
            "record_id": self.record_id,
            "title": self.title,
            "source_version": self.source_version,
            "attribution": self.attribution,
            "edition": self.edition,
        }
        if self.url:
            result["url"] = self.url
        return result


class CitationBuilder:
    """Builds citations for known reference sources."""

    @staticmethod
    def archives_of_nethys(
        record_id: str,
        title: str,
        *,
        source_version: str = "Pathfinder Player Core (2023)",
        edition: str = "PF2e",
    ) -> Citation:
        """Build citation for an Archives of Nethys record."""
        url = f"https://www.archivesofnethys.com/{record_id}"
        attribution = "Paizo Inc., Archives of Nethys, ORC License"
        return Citation(
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            record_id=f"aon:{record_id}",
            title=title,
            source_version=source_version,
            attribution=attribution,
            url=url,
            edition=edition,
        )

    @staticmethod
    def paizo_product(
        record_id: str,
        title: str,
        product: str,
        *,
        printing: str = "First Edition",
        edition: str = "PF2e",
    ) -> Citation:
        """Build citation for a Paizo product record."""
        attribution = f"Paizo Inc., {product} ({printing})"
        return Citation(
            provider=SourceProvider.PAIZO,
            record_id=f"paizo:{record_id}",
            title=title,
            source_version=f"{product} ({printing})",
            attribution=attribution,
            edition=edition,
        )

    @staticmethod
    def manual(
        record_id: str,
        title: str,
        source_version: str,
        attribution: str,
        *,
        edition: str = "PF2e",
    ) -> Citation:
        """Build citation for manually entered record."""
        return Citation(
            provider=SourceProvider.MANUAL,
            record_id=f"manual:{record_id}",
            title=title,
            source_version=source_version,
            attribution=attribution,
            edition=edition,
        )