"""Pathbuilder 2e character import and export adapter.

Parses documented/observed external JSON and native PBEX formats.
Preserves unknown fields, stable IDs, user-selected feats/spells, and exact backup roundtrip.
Diagnoses rank spell selection; distinguishes structure vs app semantic verification.
"""

from __future__ import annotations

from ttrpg_engine.integrations.pathbuilder.parser import (
    PBEX_MAGIC,
    PBEX_VERSION,
    PathbuilderFileParser,
    PathbuilderJSONParser,
    PathbuilderPartyBackup,
    PathbuilderPartyBackupParser,
    PathbuilderPBEXParser,
)
from ttrpg_engine.integrations.pathbuilder.mapper import PathbuilderEditionMapper
from ttrpg_engine.integrations.pathbuilder.provider import PATHBUILDER_PROVIDER

__all__ = [
    "PBEX_MAGIC",
    "PBEX_VERSION",
    "PathbuilderFileParser",
    "PathbuilderJSONParser",
    "PathbuilderPartyBackup",
    "PathbuilderPartyBackupParser",
    "PathbuilderPBEXParser",
    "PathbuilderEditionMapper",
    "PATHBUILDER_PROVIDER",
]
