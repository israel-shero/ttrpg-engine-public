from pathlib import Path
import unittest
from xml.etree import ElementTree

from ttrpg_engine.maps import Cell, GridMap, MapView, Terrain
from ttrpg_engine.rendering import PlayerDashboard, PublicActor

FIXTURES = Path(__file__).with_name("fixtures")
SVG = {"s": "http://www.w3.org/2000/svg"}


def projected_dashboard(*, with_hidden: bool = False) -> tuple[GridMap, PlayerDashboard]:
    terrain = {
        Cell(1, 0): Terrain.LOW_BARRIER,
        Cell(2, 0): Terrain.WALL,
        Cell(1, 1): Terrain.DIFFICULT,
    }
    positions = {"internal-scout": Cell(0, 0), "internal-ally": Cell(1, 0)}
    public_ids = {"internal-scout": "public-scout", "internal-ally": "public-ally"}
    actors = {
        "public-ally": PublicActor("Ally <2>", ("Slowed 1", "Frightened 1", "Slowed 1")),
        "public-scout": PublicActor("Scout & friend"),
    }
    initiative: tuple[str, ...] = ("public-ally", "public-scout")
    if with_hidden:
        terrain[Cell(5, 1)] = Terrain.HIGH_BARRIER
        positions.update({"gm-only-actor": Cell(0, 1), "distant-actor": Cell(4, 1)})
        public_ids["distant-actor"] = "off-map-alias"
        actors["off-map-alias"] = PublicActor("hidden label", ("hidden condition",))
        initiative = ("off-map-alias", *initiative)
    grid = GridMap(9 if with_hidden else 4, 2, terrain, positions, revision=7 if with_hidden else 0)
    view = grid.project([Cell(0, 0)], max_distance_feet=10, public_actor_ids=public_ids)
    return grid, PlayerDashboard.from_public(view, actors=actors, initiative=initiative)


class DashboardTests(unittest.TestCase):
    def test_golden_exports_are_stable_and_accessible(self) -> None:
        grid, dashboard = projected_dashboard()
        positions_before = dict(grid.positions)
        text = dashboard.to_text()
        svg = dashboard.to_svg()
        self.assertEqual(text, (FIXTURES / "dashboard.txt").read_text())
        self.assertEqual(svg, (FIXTURES / "dashboard.svg").read_text())
        self.assertEqual(dashboard.to_text(), text)
        self.assertEqual(dashboard.to_svg(), svg)
        self.assertEqual(dict(grid.positions), positions_before)

        root = ElementTree.fromstring(svg)
        self.assertEqual(root.get("role"), "img")
        title = root.find("s:title", SVG)
        description = root.find("s:desc", SVG)
        assert title is not None and description is not None
        self.assertEqual(root.get("aria-labelledby"), f"{title.get('id')} {description.get('id')}")
        self.assertEqual(description.text, text)
        self.assertIn("L  Low barrier (standard cover terrain)", text)
        self.assertIn("#2 Ally <2> at (1, 0) [Frightened 1, Slowed 1]", text)
        self.assertIn("Visible initiative order · #2, #1", text)

    def test_hidden_objects_and_internal_metadata_cannot_change_exports(self) -> None:
        _, visible = projected_dashboard()
        private_grid, mixed = projected_dashboard(with_hidden=True)
        positions_before = dict(private_grid.positions)
        self.assertEqual(visible.to_text(), mixed.to_text())
        self.assertEqual(visible.to_svg(), mixed.to_svg())
        self.assertEqual(dict(private_grid.positions), positions_before)
        self.assertEqual(private_grid.revision, 7)
        for private in ("gm-only-actor", "distant-actor", "High barrier", "hidden condition",
                        "off-map-alias", "internal-", "public-", "hidden label"):
            self.assertNotIn(private, mixed.to_text())
            self.assertNotIn(private, mixed.to_svg())

    def test_empty_and_unordered_projections(self) -> None:
        empty = PlayerDashboard.from_public(MapView(1, (), (("unmatched", Cell(2, 2)),)))
        self.assertIn("Visible cells\nNone", empty.to_text())
        self.assertIn("Visible combatants\nNone", empty.to_text())
        self.assertIn("No visible cells", empty.to_svg())
        self.assertNotIn("unmatched", empty.to_svg())

        cells = ((Cell(1, 2), Terrain.GREATER_DIFFICULT), (Cell(0, 2), Terrain.FLOOR))
        occupants = (("public-two", Cell(1, 2)), ("public-one", Cell(0, 2)))
        forward = PlayerDashboard.from_public(MapView(1, cells, occupants))
        reverse = PlayerDashboard.from_public(MapView(1, cells[::-1], occupants[::-1]))
        self.assertEqual(forward.to_text(), reverse.to_text())
        self.assertEqual(forward.to_svg(), reverse.to_svg())

    def test_display_values_are_inert_and_unsafe_controls_are_removed(self) -> None:
        cell = Cell(0, 0)
        view = MapView(1, ((cell, Terrain.FLOOR),), (("public", cell),))
        dashboard = PlayerDashboard.from_public(
            view, actors={"public": PublicActor("<script>\nLabel\x00", ("Visible\tCondition",))},
        )
        svg = dashboard.to_svg()
        self.assertNotIn("<script>", svg)
        self.assertIn("&lt;script&gt; Label", svg)
        self.assertNotIn("\x00", svg)
        self.assertIn("[Visible Condition]", dashboard.to_text())
        with self.assertRaises(TypeError):
            PlayerDashboard.from_public(GridMap(1, 1))  # type: ignore[arg-type]
