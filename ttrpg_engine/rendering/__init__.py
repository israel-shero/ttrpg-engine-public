"""Offline exports for already-authorized player views."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from xml.etree.ElementTree import Element, SubElement, indent, tostring

from ttrpg_engine.maps import FEET_PER_SQUARE, Cell, Cover, MapView, Terrain

_CELL_WIDTH = 92
_CELL_HEIGHT = 68
_MARGIN = 16
_LINE_HEIGHT = 22

_TERRAIN = {
    Terrain.FLOOR: (".", "Floor", "#ffffff"),
    Terrain.DIFFICULT: ("D", "Difficult terrain", "#fef2c6"),
    Terrain.GREATER_DIFFICULT: ("D+", "Greater difficult terrain", "#f8dba9"),
    Terrain.WALL: ("W", "Wall", "#d0d5dd"),
    Terrain.GLASS: ("G", "Glass", "#d9f2fc"),
    Terrain.SCREEN: ("S", "Screen", "#e7e0f5"),
    Terrain.LOW_BARRIER: ("L", "Low barrier", "#ccebdd"),
    Terrain.HIGH_BARRIER: ("H", "High barrier", "#aed9c5"),
}


def _single_line(value: str) -> str:
    """Keep display text on one line and remove nonprinting control characters."""
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


@dataclass(frozen=True, slots=True)
class PublicActor:
    """A display label and conditions approved for the same audience as the map."""

    label: str
    conditions: tuple[str, ...] = ()


def _coordinate(cell: Cell) -> str:
    return f"({cell.x}, {cell.y})"


@dataclass(frozen=True, slots=True)
class _Token:
    number: int
    cell: Cell
    actor: PublicActor

    def summary(self) -> str:
        label = _single_line(self.actor.label) or "Combatant"
        conditions = sorted({_single_line(item) for item in self.actor.conditions} - {""})
        suffix = f" [{', '.join(conditions)}]" if conditions else ""
        return f"#{self.number} {label} at {_coordinate(self.cell)}{suffix}"


@dataclass(frozen=True, slots=True)
class PlayerDashboard:
    """Immutable presentation of a MapView and optional public actor details.

    Create with from_public. Authorize MapView and PublicActor data for the same
    recipient before export. GM views and authoritative state have no render path
    through this module.
    """

    _cells: tuple[tuple[Cell, Terrain], ...]
    _tokens: tuple[_Token, ...]
    _initiative: tuple[int, ...]

    @classmethod
    def from_public(
        cls, map_view: MapView, *, actors: Mapping[str, PublicActor] | None = None,
        initiative: tuple[str, ...] = (),
    ) -> PlayerDashboard:
        """Join public actor aliases onto visible tiles and discard unmatched aliases."""
        if not isinstance(map_view, MapView):
            raise TypeError("a public MapView is required")
        cells = tuple(sorted(map_view.cells, key=lambda item: (item[0].y, item[0].x)))
        visible_cells = {cell for cell, _ in cells}
        occupants = sorted(
            ((alias, cell) for alias, cell in map_view.occupants if cell in visible_cells),
            key=lambda item: (item[1].y, item[1].x, item[0]),
        )
        details = actors if actors is not None else {}
        numbers = {alias: number for number, (alias, _) in enumerate(occupants, 1)}
        tokens = tuple(
            _Token(number, cell, details.get(alias, PublicActor("Combatant")))
            for number, (alias, cell) in enumerate(occupants, 1)
        )
        turn_order = tuple(dict.fromkeys(numbers[alias] for alias in initiative if alias in numbers))
        return cls(cells, tokens, turn_order)

    def _legend(self) -> list[str]:
        lines = [f"Grid coordinates (x, y). {FEET_PER_SQUARE} ft per square."]
        present = {terrain for _, terrain in self._cells}
        for terrain, (symbol, label, _) in _TERRAIN.items():
            if terrain in present:
                cover = terrain.cover
                suffix = f" ({cover.name.lower()} cover terrain)" if cover is not Cover.NONE else ""
                lines.append(f"{symbol}  {label}{suffix}")
        if self._tokens:
            lines.append("#  Visible combatant")
        return lines

    def _state(self) -> list[str]:
        lines = ["Visible combatants"]
        lines.extend(token.summary() for token in self._tokens)
        if not self._tokens:
            lines.append("None")
        if self._initiative:
            order = ", ".join(f"#{number}" for number in self._initiative)
            lines.append(f"Visible initiative order · {order}")
        return lines

    def to_text(self) -> str:
        """Export a readable map, legend and public combatant state."""
        lines = ["Tactical map", *self._legend(), "", "Visible cells"]
        markers = {token.cell: token.number for token in self._tokens}
        for cell, terrain in self._cells:
            marker = f"  #{markers[cell]}" if cell in markers else ""
            lines.append(f"{_coordinate(cell)}  {_TERRAIN[terrain][0]}{marker}")
        if not self._cells:
            lines.append("None")
        return "\n".join([*lines, "", *self._state()]) + "\n"

    def to_svg(self) -> str:
        """Export standalone SVG with a text description equivalent to the map."""
        left = min((cell.x for cell, _ in self._cells), default=0)
        top = min((cell.y for cell, _ in self._cells), default=0)
        columns = max((cell.x for cell, _ in self._cells), default=left) - left + 1
        rows = max((cell.y for cell, _ in self._cells), default=top) - top + 1
        grid_height = rows * _CELL_HEIGHT
        footer = [*self._legend(), "", *self._state()]
        width = max(columns * _CELL_WIDTH, max(map(len, footer)) * 14) + 2 * _MARGIN
        height = 3 * _MARGIN + grid_height + len(footer) * _LINE_HEIGHT
        svg = Element("svg", {
            "xmlns": "http://www.w3.org/2000/svg", "role": "img",
            "aria-labelledby": "tactical-title tactical-description",
            "viewBox": f"0 0 {width} {height}", "width": str(width), "height": str(height),
        })
        SubElement(svg, "title", {"id": "tactical-title"}).text = "Tactical map"
        SubElement(svg, "desc", {"id": "tactical-description"}).text = self.to_text()
        display = SubElement(svg, "g", {
            "aria-hidden": "true", "font-family": "sans-serif", "font-size": "14",
            "fill": "#17212e",
        })
        SubElement(display, "rect", {
            "width": str(width), "height": str(height), "fill": "#ffffff",
        })
        markers = {token.cell: token.number for token in self._tokens}
        for cell, terrain in self._cells:
            x = _MARGIN + (cell.x - left) * _CELL_WIDTH
            y = _MARGIN + (cell.y - top) * _CELL_HEIGHT
            symbol, _, fill = _TERRAIN[terrain]
            SubElement(display, "rect", {
                "x": str(x), "y": str(y), "width": str(_CELL_WIDTH), "height": str(_CELL_HEIGHT),
                "fill": fill, "stroke": "#667085",
            })
            _text(display, x + 8, y + 19, _coordinate(cell))
            _text(display, x + 8, y + 49, symbol)
            if cell in markers:
                _text(display, x + 47, y + 49, f"#{markers[cell]}")
        if not self._cells:
            _text(display, _MARGIN, _MARGIN + 19, "No visible cells")
        for index, line in enumerate(footer, 1):
            if line:
                _text(display, _MARGIN, 2 * _MARGIN + grid_height + index * _LINE_HEIGHT, line)
        indent(svg)
        return tostring(svg, encoding="unicode") + "\n"


def _text(parent: Element, x: int, y: int, content: str) -> None:
    SubElement(parent, "text", {"x": str(x), "y": str(y)}).text = content
