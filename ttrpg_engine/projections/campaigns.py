"""Allowlisted player campaign projections over an authoritative source."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from ttrpg_engine.contracts import Visibility


@dataclass(frozen=True, slots=True)
class CampaignLabel:
    name: str
    ruleset_id: str
    ruleset_version: str

    def public(self, public_id: str) -> dict[str, object]:
        return {
            "campaign_id": public_id,
            "name": self.name,
            "ruleset": {"id": self.ruleset_id, "version": self.ruleset_version},
        }


@dataclass(frozen=True, slots=True)
class PartyMember:
    actor_id: str
    name: str
    visibility: Visibility
    hp: tuple[int, int] | None
    hp_visibility: Visibility

    def public(self, public_id: str) -> dict[str, object] | None:
        if self.visibility is not Visibility.PUBLIC:
            return None
        hp = None
        if self.hp is not None and self.hp_visibility is Visibility.PUBLIC:
            current, maximum = self.hp
            hp = {"current": current, "maximum": maximum}
        return {"actor_id": public_id, "name": self.name, "hp": hp}


class CampaignIndex(Protocol):
    """Read-only source of current membership candidates and player display data."""

    def campaign_ids(self, principal_id: str) -> Iterable[str]: ...
    def label(self, campaign_id: str) -> CampaignLabel | None: ...
    def party(self, campaign_id: str) -> Iterable[PartyMember]: ...
