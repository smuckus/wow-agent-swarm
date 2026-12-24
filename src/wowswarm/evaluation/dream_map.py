"""Coordinate maps of recorded movement and server area discoveries."""

from collections import defaultdict
from io import BytesIO
from math import floor

from PIL import Image, ImageDraw

from wowswarm.client.events import player_visible

_CELL = 25
_MOVEMENT = {"entered_world", "teleported", "move_sample", "move_finished", "move_interrupted"}


class DreamMap:
    def __init__(self, records: list[dict]):
        self.trails = defaultdict(list)
        self.discoveries = defaultdict(list)
        locations = {}
        for record in records:
            row = record["raw"]
            if record["source"] != "client.jsonl" or not player_visible(row):
                continue
            journal = row.get("journal_id")
            map_id, previous = locations.get(journal, (None, None))
            observed_map = row.get("map", row.get("map_id", map_id))
            if observed_map != map_id or row["kind"] in {"entered_world", "teleported"}:
                map_id, previous = observed_map, None
            if map_id is not None:
                if row["kind"] in _MOVEMENT and (position := row.get("position")):
                    previous = {"x": position["x"], "y": position["y"], "id": record["id"]}
                    self.trails[map_id].append(previous)
                elif row["kind"] == "area_discovered" and previous:
                    self.discoveries[map_id].append(
                        {
                            **previous,
                            "id": record["id"],
                            "area": row.get("area"),
                            "position_source": "last recorded position",
                        }
                    )
            locations[journal] = map_id, previous

    def catalog(self) -> list[dict]:
        return [
            {"map_id": map_id, "last_position": points[-1], "movement_samples": len(points)}
            for map_id, points in self.trails.items()
        ]

    def read(self, map_id: int, x: float | None, y: float | None, cells: int = 19) -> dict:
        points = self.trails.get(map_id)
        if not points:
            return {"error": "No world position was recorded for that map."}
        if type(cells) is not int or not 5 <= cells <= 41:
            return {"error": "Choose a window between 5 and 41 cells across."}
        last = points[-1]
        north, west = (
            floor((last[k] if v is None else v) / _CELL) for k, v in (("x", x), ("y", y))
        )
        top, left = north + cells // 2, west + cells // 2

        def tile(point):
            return floor(point["x"] / _CELL), floor(point["y"] / _CELL)

        visited = {tile(point) for point in points}
        discoveries = {
            tile(point): point
            for point in self.discoveries[map_id]
            if top - cells < tile(point)[0] <= top and left - cells < tile(point)[1] <= left
        }
        grid = []
        for row in range(cells):
            line = []
            for col in range(cells):
                cell = top - row, left - col
                line.append(
                    "@"
                    if cell == tile(last)
                    else "D"
                    if cell in discoveries
                    else "+"
                    if cell in visited
                    else "?"
                )
            grid.append("".join(line))
        return {
            "map_id": map_id,
            "grid": grid,
            "cell_yards": _CELL,
            "north_up": True,
            "top_left_cell_center": {"x": (top + 0.5) * _CELL, "y": (left + 0.5) * _CELL},
            "legend": {
                "@": "last position",
                "D": "server reported area discovery",
                "+": "recorded movement sample",
                "?": "no movement recorded in this hour",
            },
            "coordinates": "World x increases north, y increases west. Right subtracts y.",
            "discoveries": list(discoveries.values())[:20],
        }


def draw_coverage(view: dict) -> bytes:
    """Draw the same coverage cells and coordinate axes sent in the text response."""
    grid = view["grid"]
    cell = 16
    inset = 56
    size = len(grid) * cell
    image = Image.new("RGB", (size + inset + 16, size + inset + 58), "#111a25")
    draw = ImageDraw.Draw(image)
    colors = {"@": "#ffda75", "D": "#84cf8a", "+": "#50c8e0", "?": "#243447"}
    origin = view["top_left_cell_center"]
    stride = view["cell_yards"]
    draw.text((inset, 7), f"Map {view['map_id']}   North up   World coordinates", fill="#ffffff")
    for index, row in enumerate(grid):
        if index % 4 == 0:
            draw.text(
                (5, inset + index * cell + 3), f"{origin['x'] - index * stride:.0f}", fill="#ffffff"
            )
            draw.text(
                (inset + index * cell, inset - 16),
                f"{origin['y'] - index * stride:.0f}",
                fill="#ffffff",
            )
        for column, symbol in enumerate(row):
            x, y = inset + column * cell, inset + index * cell
            draw.rectangle((x, y, x + cell - 2, y + cell - 2), fill=colors[symbol])
    for index, (symbol, label) in enumerate(
        (
            ("@", "Last position"),
            ("D", "Area discovery"),
            ("+", "Travel"),
            ("?", "No samples"),
        )
    ):
        x = 8 + (index % 2) * ((size + inset) // 2)
        y = inset + size + 9 + (index // 2) * 19
        draw.rectangle((x, y, x + 8, y + 8), fill=colors[symbol])
        draw.text((x + 14, y - 1), label, fill="#ffffff")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
