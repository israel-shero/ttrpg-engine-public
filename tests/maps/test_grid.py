import json
import unittest
from xml.etree.ElementTree import fromstring

from ttrpg_engine.maps import (
    Cell,
    Cover,
    GridError,
    GridMap,
    MovementCost,
    PositionEvent,
    Terrain,
    distance,
)


class GridTests(unittest.TestCase):
    def test_alternating_diagonal_distance_and_terrain_cost(self):
        start = Cell(0, 0)
        difficult = Cell(1, 1)
        greater = Cell(2, 2)
        end = Cell(3, 2)
        grid = GridMap(
            4,
            4,
            {difficult: Terrain.DIFFICULT, greater: Terrain.GREATER_DIFFICULT},
            {"actor": start},
        )
        self.assertEqual(distance(start, end), 20)
        self.assertEqual(distance(end, start), 20)
        self.assertEqual(distance(start, Cell(3, 3)), 20)
        self.assertEqual(
            grid.movement_cost("actor", [start, difficult, greater, end]),
            MovementCost(35, 2),
        )
        self.assertEqual(
            grid.movement_cost("actor", [start, difficult], diagonals_used=1),
            MovementCost(15, 2),
        )
        self.assertEqual(grid.movement_cost("actor", [start]), MovementCost(0, 0))

    def test_invalid_or_blocked_paths(self):
        start = Cell(0, 0)
        grid = GridMap(
            4, 4, {Cell(1, 0): Terrain.WALL}, {"actor": start, "other": Cell(0, 1)}
        )
        for path in (
            [],
            [Cell(1, 1)],
            [start, start],
            [start, Cell(2, 0)],
            [start, Cell(-1, 0)],
            [start, Cell(1, 0)],
            [start, Cell(0, 1)],
            [start, Cell(1, 1)],
        ):
            with self.subTest(path=path), self.assertRaises(GridError):
                grid.movement_cost("actor", path)
        with self.assertRaises(GridError):
            grid.movement_cost("actor", [start], diagonals_used=-1)

    def test_map_input_and_immutability(self):
        start = Cell(0, 0)
        end = Cell(1, 0)
        tiles = {end: Terrain.DIFFICULT}
        positions = {"actor": start}
        grid = GridMap(2, 2, tiles, positions)
        tiles[end] = Terrain.WALL
        positions["actor"] = end
        self.assertEqual(grid.tile(end), Terrain.DIFFICULT)
        self.assertEqual(grid.positions["actor"], start)
        with self.assertRaises(GridError):
            Cell(True, 0)
        for kwargs in (
            {"version": 2},
            {"width": 0},
            {"revision": -1},
            {"positions": {"": start}},
            {"positions": {"a": start, "b": start}},
            {"positions": {"a": end}, "terrain": {end: Terrain.WALL}},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(GridError):
                GridMap(**({"width": 2, "height": 2} | kwargs))

    def test_sight_effect_and_cover_are_distinct(self):
        source, middle, target = Cell(0, 0), Cell(1, 0), Cell(2, 0)
        cases = (
            (Terrain.FLOOR, True, True, Cover.NONE),
            (Terrain.WALL, False, False, Cover.TOTAL),
            (Terrain.GLASS, True, False, Cover.TOTAL),
            (Terrain.SCREEN, False, True, Cover.NONE),
            (Terrain.LOW_BARRIER, True, True, Cover.STANDARD),
            (Terrain.HIGH_BARRIER, True, True, Cover.GREATER),
        )
        for terrain, sight, effect, cover in cases:
            grid = GridMap(3, 1, {middle: terrain})
            with self.subTest(terrain=terrain):
                self.assertEqual(grid.line_of_sight(source, target), sight)
                self.assertEqual(grid.line_of_effect(source, target), effect)
                self.assertEqual(grid.cover(source, target), cover)
                self.assertTrue(grid.line_of_sight(source, middle))
        occupied = GridMap(3, 1, positions={"actor": middle, "target": target})
        self.assertEqual(occupied.cover(source, target), Cover.LESSER)
        self.assertEqual(occupied.cover(source, middle), Cover.NONE)
        wall = GridMap(3, 1, {target: Terrain.WALL})
        self.assertFalse(wall.line_of_effect(source, target))
        self.assertFalse(wall.line_of_effect(target, source))

    def test_center_ray_corner_and_reach(self):
        source, target = Cell(0, 0), Cell(2, 2)
        open_grid = GridMap(4, 4)
        self.assertTrue(open_grid.in_reach(source, target, 10))
        self.assertFalse(open_grid.in_reach(source, target, 5))
        self.assertFalse(open_grid.in_reach(source, Cell(3, 3), 15))
        self.assertTrue(open_grid.in_reach(source, Cell(3, 3), 20))
        grid = GridMap(4, 4, {Cell(1, 0): Terrain.WALL})
        self.assertFalse(grid.line_of_sight(source, target))
        self.assertFalse(grid.line_of_sight(target, source))
        self.assertFalse(grid.in_reach(source, target, 10))
        self.assertTrue(grid.line_of_sight(source, Cell(1, 3)))
        with self.assertRaises(GridError):
            grid.in_reach(source, target, -5)

    def test_replay_rebuilds_positions_and_rejects_invalid_history(self):
        grid = GridMap(4, 3)
        start, middle, end = Cell(0, 0), Cell(1, 1), Cell(2, 1)
        events = (
            PositionEvent(1, "actor", None, start),
            PositionEvent(2, "actor", start, middle),
            PositionEvent(3, "other", None, start),
            PositionEvent(4, "actor", middle, end),
            PositionEvent(5, "other", start, None),
        )
        result = grid.replay(events)
        self.assertEqual(result, grid.replay(events[:2]).replay(events[2:]))
        self.assertEqual(result.positions, {"actor": end})
        self.assertEqual(result.revision, 5)
        self.assertFalse(grid.positions)
        for event in (
            events[0],
            PositionEvent(6, "actor", start, middle),
            PositionEvent(6, "actor", end, end),
            PositionEvent(6, "other", None, end),
            PositionEvent(6, "actor", end, middle, grid_version=2),
        ):
            with self.subTest(event=event), self.assertRaises(GridError):
                result.apply(event)

    def test_fog_serializers_omit_hidden_cells_and_actor_ids(self):
        observer, wall, hidden = Cell(0, 0), Cell(1, 0), Cell(2, 0)
        grid = GridMap(
            20,
            1,
            {wall: Terrain.WALL, hidden: Terrain.DIFFICULT},
            {"internal-observer": observer, "internal-hidden": hidden},
        )
        authorized = {"internal-observer": "public-a", "internal-hidden": "public-b"}
        view = grid.project(
            [observer], max_distance_feet=20, public_actor_ids=authorized
        )
        expected = {
            "version": 1,
            "cells": [[0, 0, "floor"], [1, 0, "wall"]],
            "occupants": [["public-a", 0, 0]],
        }
        self.assertEqual(json.loads(view.to_text()), expected)
        svg = fromstring(view.to_svg())
        self.assertEqual(svg.attrib["viewBox"], "0 0 2 1")
        self.assertEqual(
            [element.attrib for element in svg],
            [
                {"x": "0", "y": "0", "width": "1", "height": "1", "class": "floor"},
                {"x": "1", "y": "0", "width": "1", "height": "1", "class": "wall"},
                {"cx": "0.5", "cy": "0.5", "r": ".25"},
            ],
        )
        self.assertEqual(
            grid.project(
                [observer], max_distance_feet=0, public_actor_ids={}
            ).occupants,
            (),
        )
        redacted = GridMap(3, 1, {wall: Terrain.WALL}, {"internal-observer": observer})
        self.assertEqual(
            view,
            redacted.project(
                [observer],
                max_distance_feet=20,
                public_actor_ids=authorized,
            ),
        )
        empty = grid.project([], max_distance_feet=0, public_actor_ids=authorized)
        self.assertEqual(json.loads(empty.to_text())["cells"], [])
        self.assertEqual(list(fromstring(empty.to_svg())), [])
        with self.assertRaises(GridError):
            grid.project([observer], max_distance_feet=-1, public_actor_ids=authorized)
