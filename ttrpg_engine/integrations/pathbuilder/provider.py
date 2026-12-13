"""Pathbuilder 2e provider definition and edition mappings."""

from __future__ import annotations

from ttrpg_engine.integrations.common.records import (
    Capability,
    Edition,
    EditionMapping,
    Provider,
)

PB2E_SOURCE = Edition("pathfinder2e", "player-core")
PB2E_TARGET = Edition("pf2e-remaster", "player-core")

PATHBUILDER_PROVIDER = Provider(
    name="pathbuilder",
    capabilities=frozenset({Capability.FILE_IMPORT}),
    edition_mappings=frozenset({EditionMapping(PB2E_SOURCE, PB2E_TARGET)}),
)