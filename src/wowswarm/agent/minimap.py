"""Render a north-up model input from one character's observations."""

import base64
import io
import math
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

from wowswarm.dashboard.areas import AreaLookup


@lru_cache(maxsize=4)
def _area_lookup(data_dir: str) -> AreaLookup:
    root = Path(data_dir)
    return AreaLookup(root / "mangosd/extracted-data")


def _data_dir(value: str | Path | None) -> str | None:
    if value is not None:
        return os.path.expanduser(os.fspath(value))
    return os.environ.get("WOWSWARM_DATA_DIR")


def discovery_names(
    map_id: int | None,
    flags: list[int] | None,
    *,
    data_dir: str | Path | None = None,
) -> list[str]:
    data_dir = _data_dir(data_dir)
    if not (data_dir and flags is not None):
        return []
    areas = _area_lookup(data_dir).by_flag
    return [
        area.name for flag in flags if (area := areas.get((map_id, flag))) is not None and area.name
    ]


def minimap_url(
    client_state: dict, *, data_dir: str | Path | None = None
) -> str | None:
    me = client_state.get("me") or {}
    origin = me.get("position")
    if origin is None:
        return None
    spatial = client_state.get("spatial") or {}
    waypoints = spatial.get("recent_waypoints", [])
    sightings = [
        sighting for group in spatial.get("quest_sightings", {}).values() for sighting in group
    ]
    size, center = 384, 192
    radius = max(
        80,
        min(300, max((sighting["yards"] for sighting in sightings), default=0) + 15),
    )
    scale = 163 / radius
    image = Image.new("RGB", (size, size), "#16202a")
    draw = ImageDraw.Draw(image)
    flags = spatial.get("explored_area_flags")
    data_dir = _data_dir(data_dir)
    if data_dir and flags is not None and isinstance(me.get("map"), int):
        lookup = _area_lookup(data_dir)
        discovered = set(flags)
        for top in range(24, 353, 8):
            x = origin["x"] - (top + 4 - center) / scale
            for left in range(24, 360, 8):
                y = origin["y"] - (left + 4 - center) / scale
                if lookup.flag(me["map"], x, y) in discovered:
                    draw.rectangle((left, top, left + 7, top + 7), fill="#30483d")

    def project(p):
        return (
            round(center - (p["y"] - origin["y"]) * scale),
            round(center - (p["x"] - origin["x"]) * scale),
        )

    def marker(p, r, color):
        x, y = project(p)
        draw.ellipse((x - r, y - r, x + r, y + r), fill=color)

    spacing = round(scale * 25)
    for offset in range(spacing, center - 12, spacing):
        for sign in (-1, 1):
            axis = center + offset * sign
            draw.line((axis, 24, axis, 355), fill="#263746")
            draw.line((24, axis, 360, axis), fill="#263746")

    for point in waypoints:
        marker(point["position"], 8, "#477a84")
    for point in client_state.get("nearby", []):
        if p := point.get("position"):
            marker(p, 2, "#9caebd")
    for i, sighting in enumerate(sightings[:9], 1):
        x, y = project(sighting["position"])
        if 16 < x < size - 16 and 25 < y < size - 30:
            marker(sighting["position"], 7, "#b77d36")
            draw.text((x, y), str(i), fill="white", anchor="mm", stroke_width=1)
    marker(origin, 5, "#f1faff")
    facing = origin.get("o", 0.0)
    tip = (center - 14 * math.sin(facing), center - 14 * math.cos(facing))
    draw.line(((center, center), tip), fill="#f1faff", width=3)
    draw.text((center, 6), "N", fill="white", anchor="mt")
    draw.text((size - 9, 11), "1 grid = 25 yd", fill="#d2dce4", anchor="rt")
    draw.text(
        (9, 362), "White: you  Blue: visited  Gold: sightings  Green: discovered", fill="#d2dce4"
    )
    summary = (
        "Map discoveries unavailable" if flags is None else f"Game map discoveries: {len(flags)}"
    )
    draw.text((9, 374), summary, fill="#d2dce4")

    output = io.BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
