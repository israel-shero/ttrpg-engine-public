"""Player checkpoint projection from separately reviewed public source material."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReviewedPlayerCheckpoint:
    """Populate from the approved player-facing source, never the combined import."""

    source_label: str
    source_checkpoint: str
    location: str
    phase: str
    description: str
    pending_decisions: tuple[str, ...] = ()

    def project(self, *, revision: int, encounter_active: bool) -> dict[str, str | int | bool | list[str]]:
        return {
            "source_label": self.source_label,
            "source_checkpoint": self.source_checkpoint,
            "location": self.location,
            "phase": self.phase,
            "description": self.description,
            "pending_decisions": list(self.pending_decisions),
            "revision": revision,
            "encounter_active": encounter_active,
        }
