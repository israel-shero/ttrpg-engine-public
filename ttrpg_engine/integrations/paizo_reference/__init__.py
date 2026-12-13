"""Pathfinder and Starfinder reference-source access and citation support.

Provides source record models, citation builders and manual import for permitted
PF2e reference data. No automated scraping or bulk extraction.
"""

from __future__ import annotations

from ttrpg_engine.integrations.paizo_reference.citation import (
    Citation,
    CitationBuilder,
    SourceProvider,
)
from ttrpg_engine.integrations.paizo_reference.license import (
    LicenseType,
    LicenseValidator,
)
from ttrpg_engine.integrations.paizo_reference.record import (
    Edition,
    ReferenceRecord,
    SourceRecord,
)

__all__ = [
    "Citation",
    "CitationBuilder",
    "SourceProvider",
    "LicenseType",
    "LicenseValidator",
    "Edition",
    "ReferenceRecord",
    "SourceRecord",
]