"""Version 1 square-grid geometry and renderer-independent map state."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from types import MappingProxyType
from xml.etree.ElementTree import Element, SubElement, tostring

GRID_VERSION = 1
FEET_PER_SQUARE = 5


class GridError(ValueError):
    """Invalid grid data or blocked movement."""


@dataclass(frozen=True, slots=True, order=True)
class Cell:
    x: int
    y: int

    def __post_init__(self) -> None:
        if type(self.x) is not int or type(self.y) is not int:
            raise GridError("cell coordinates must be integers")

    def offset(self, x: int, y: int) -> Cell:
        return Cell(self.x + x, self.y + y)


def distance(source: Cell, target: Cell) -> int:
    """Measure feet with alternating 5-foot and 10-foot diagonals."""
    dx = abs(source.x - target.x)
    dy = abs(source.y - target.y)
    return FEET_PER_SQUARE * (max(dx, dy) + min(dx, dy) // 2)


class Cover(IntEnum):
    NONE = 0
    LESSER = 1
    STANDARD = 2
    GREATER = 3
    TOTAL = 4


class Terrain(StrEnum):
    FLOOR = "floor"
    DIFFICULT = "difficult"
    GREATER_DIFFICULT = "greater_difficult"
    WALL = "wall"
    GLASS = "glass"
    SCREEN = "screen"
    LOW_BARRIER = "low_barrier"
    HIGH_BARRIER = "high_barrier"

    @property
    def extra_feet(self) -> int:
        return {Terrain.DIFFICULT: 5, Terrain.GREATER_DIFFICULT: 10}.get(self, 0)

    @property
    def blocks_movement(self) -> bool:
        return self in (Terrain.WALL, Terrain.GLASS)

    @property
    def blocks_sight(self) -> bool:
        return self in (Terrain.WALL, Terrain.SCREEN)

    @property
    def blocks_effect(self) -> bool:
        return self in (Terrain.WALL, Terrain.GLASS)

    @property
    def cover(self) -> Cover:
        return {
            Terrain.LOW_BARRIER: Cover.STANDARD,
            Terrain.HIGH_BARRIER: Cover.GREATER,
        }.get(self, Cover.NONE)


@dataclass(frozen=True, slots=True)
class MovementCost:
    feet: int
    diagonals_used: int


@dataclass(frozen=True, slots=True)
class PositionEvent:
    """Trusted, committed placement, movement or removal at a specific revision.

    A missing origin means placement. A missing destination means removal.
    Replaying applies the recorded endpoint without recalculating movement cost.
    """

    revision: int
    actor_id: str
    origin: Cell | None
    destination: Cell | None
    grid_version: int = GRID_VERSION


@dataclass(frozen=True, slots=True)
class GridMap:
    width: int
    height: int
    terrain: Mapping[Cell, Terrain] = field(default_factory=dict)
    positions: Mapping[str, Cell] = field(default_factory=dict)
    version: int = GRID_VERSION
    revision: int = 0

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != GRID_VERSION:
            raise GridError("unsupported grid version")
        if any(
            type(size) is not int or size <= 0 for size in (self.width, self.height)
        ):
            raise GridError("grid dimensions must be positive integers")
        if type(self.revision) is not int or self.revision < 0:
            raise GridError("invalid map revision")
        object.__setattr__(self, "terrain", MappingProxyType(dict(self.terrain)))
        object.__setattr__(self, "positions", MappingProxyType(dict(self.positions)))
        for cell, terrain in self.terrain.items():
            self._require_cell(cell)
            if not isinstance(terrain, Terrain):
                raise GridError("invalid terrain")
        occupied: set[Cell] = set()
        for actor, cell in self.positions.items():
            if not isinstance(actor, str) or not actor:
                raise GridError("invalid actor ID")
            if self.tile(cell).blocks_movement or cell in occupied:
                raise GridError("invalid occupied cell")
            occupied.add(cell)

    def _require_cell(self, cell: Cell) -> None:
        if not isinstance(cell, Cell) or not (
            0 <= cell.x < self.width and 0 <= cell.y < self.height
        ):
            raise GridError("cell is outside the grid")

    def tile(self, cell: Cell) -> Terrain:
        self._require_cell(cell)
        return self.terrain.get(cell, Terrain.FLOOR)

    def movement_cost(
        self, actor_id: str, path: Sequence[Cell], *, diagonals_used: int = 0
    ) -> MovementCost:
        """Validate a ground path including its origin. Carry parity across actions."""
        if type(diagonals_used) is not int or diagonals_used < 0:
            raise GridError("invalid diagonal count")
        if not path or self.positions.get(actor_id) != path[0]:
            raise GridError("path must begin at the actor's current cell")
        occupied = set(self.positions.values()) - {path[0]}
        feet = 0
        for source, target in zip(path, path[1:]):
            terrain = self.tile(target)
            dx, dy = target.x - source.x, target.y - source.y
            if max(abs(dx), abs(dy)) != 1:
                raise GridError("movement must use adjacent cells")
            if terrain.blocks_movement or target in occupied:
                raise GridError("blocked destination")
            feet += FEET_PER_SQUARE + terrain.extra_feet
            if dx and dy:
                if any(
                    self.tile(side).blocks_movement
                    for side in (
                        source.offset(dx, 0),
                        source.offset(0, dy),
                    )
                ):
                    raise GridError("movement crosses a blocked corner")
                feet += FEET_PER_SQUARE * (diagonals_used % 2)
                diagonals_used += 1
        return MovementCost(feet, diagonals_used)

    def line_of_sight(self, source: Cell, target: Cell) -> bool:
        """Opaque endpoints can be seen, but block sight to cells beyond them."""
        return all(
            not self.tile(cell).blocks_sight
            for cell in self._intervening(source, target)
        )

    def line_of_effect(self, source: Cell, target: Cell) -> bool:
        if self.tile(source).blocks_effect or self.tile(target).blocks_effect:
            return False
        return all(
            not self.tile(cell).blocks_effect
            for cell in self._intervening(source, target)
        )

    def cover(self, source: Cell, target: Cell) -> Cover:
        if not self.line_of_effect(source, target):
            return Cover.TOTAL
        between = tuple(self._intervening(source, target))
        occupied = set(self.positions.values())
        return max(
            (
                max(
                    self.tile(cell).cover,
                    Cover.LESSER if cell in occupied else Cover.NONE,
                )
                for cell in between
            ),
            default=Cover.NONE,
        )

    def in_reach(self, source: Cell, target: Cell, reach_feet: int) -> bool:
        """Check geometric reach and line of effect for single-cell creatures."""
        if type(reach_feet) is not int or reach_feet < 0:
            raise GridError("reach must be a nonnegative integer")
        self._require_cell(source)
        self._require_cell(target)
        if reach_feet == 10:
            within_distance = (
                max(abs(source.x - target.x), abs(source.y - target.y)) <= 2
            )
        else:
            within_distance = distance(source, target) <= reach_feet
        return within_distance and self.line_of_effect(source, target)

    def apply(self, event: PositionEvent) -> GridMap:
        if type(event.grid_version) is not int or event.grid_version != self.version:
            raise GridError("position event has an incompatible grid version")
        if type(event.revision) is not int or event.revision != self.revision + 1:
            raise GridError("position event is out of sequence")
        if (
            self.positions.get(event.actor_id) != event.origin
            or event.origin == event.destination
        ):
            raise GridError("position event does not match current position")
        positions = dict(self.positions)
        if event.destination is None:
            del positions[event.actor_id]
        else:
            positions[event.actor_id] = event.destination
        return GridMap(
            self.width,
            self.height,
            self.terrain,
            positions,
            self.version,
            event.revision,
        )

    def replay(self, events: Iterable[PositionEvent]) -> GridMap:
        state = self
        for event in events:
            state = state.apply(event)
        return state

    def project(
        self,
        observers: Iterable[Cell],
        *,
        max_distance_feet: int,
        public_actor_ids: Mapping[str, str],
    ) -> MapView:
        """Project from authorized observer cells using preauthorized public actor IDs."""
        if type(max_distance_feet) is not int or max_distance_feet < 0:
            raise GridError("vision radius must be a nonnegative integer")
        visible: set[Cell] = set()
        radius = max_distance_feet // FEET_PER_SQUARE
        for origin in observers:
            self._require_cell(origin)
            for y in range(
                max(0, origin.y - radius), min(self.height, origin.y + radius + 1)
            ):
                for x in range(
                    max(0, origin.x - radius), min(self.width, origin.x + radius + 1)
                ):
                    cell = Cell(x, y)
                    if distance(
                        origin, cell
                    ) <= max_distance_feet and self.line_of_sight(origin, cell):
                        visible.add(cell)
        return MapView(
            self.version,
            tuple((cell, self.tile(cell)) for cell in sorted(visible)),
            tuple(
                sorted(
                    (public_actor_ids[actor], cell)
                    for actor, cell in self.positions.items()
                    if cell in visible and actor in public_actor_ids
                )
            ),
        )

    def _intervening(self, source: Cell, target: Cell) -> Iterator[Cell]:
        """Walk center-to-center boundary crossings, including corner touches."""
        self._require_cell(source)
        self._require_cell(target)
        dx, dy = target.x - source.x, target.y - source.y
        nx, ny = abs(dx), abs(dy)
        step_x, step_y = (1 if dx > 0 else -1), (1 if dy > 0 else -1)
        x_crossings = y_crossings = 0
        cell = source
        while cell != target:
            x_order = (2 * x_crossings + 1) * ny
            y_order = (2 * y_crossings + 1) * nx
            if x_order == y_order:
                yield cell.offset(step_x, 0)
                yield cell.offset(0, step_y)
            if x_order <= y_order:
                cell = cell.offset(step_x, 0)
                x_crossings += 1
            if y_order <= x_order:
                cell = cell.offset(0, step_y)
                y_crossings += 1
            if cell != target:
                yield cell


@dataclass(frozen=True, slots=True)
class MapView:
    """Public cell and occupant data suitable for text or SVG rendering."""

    version: int
    cells: tuple[tuple[Cell, Terrain], ...]
    occupants: tuple[tuple[str, Cell], ...]

    def to_text(self) -> str:
        return json.dumps(
            {
                "version": self.version,
                "cells": [
                    [cell.x, cell.y, terrain.value] for cell, terrain in self.cells
                ],
                "occupants": [
                    [actor, cell.x, cell.y] for actor, cell in self.occupants
                ],
            }
        )

    def to_svg(self) -> str:
        svg = Element("svg", {"xmlns": "http://www.w3.org/2000/svg"})
        if self.cells:
            xs, ys = zip(*((cell.x, cell.y) for cell, _ in self.cells))
            svg.set(
                "viewBox",
                f"{min(xs)} {min(ys)} {max(xs) - min(xs) + 1} {max(ys) - min(ys) + 1}",
            )
        for cell, terrain in self.cells:
            SubElement(
                svg,
                "rect",
                {
                    "x": str(cell.x),
                    "y": str(cell.y),
                    "width": "1",
                    "height": "1",
                    "class": terrain.value,
                },
            )
        for _, cell in self.occupants:
            SubElement(
                svg, "circle", {"cx": f"{cell.x}.5", "cy": f"{cell.y}.5", "r": ".25"}
            )
        return tostring(svg, encoding="unicode")
