"""Client-derived zone and world map views for agent reasoning.

The dashboard renders the same geographic data in a browser. Agents use these
bounded projections so long-term reasoning can compare current position, visited
routes and quest sightings on both the zone frame and the continent frame.
"""

from __future__ import annotations

import base64
import colorsys
import io
import math
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

from wowswarm.dashboard.areas import AreaLookup, WorldMapArea

CONTINENT_NAMES = {0: "Eastern Kingdoms", 1: "Kalimdor"}
MAX_ROUTE_POINTS = 32


@lru_cache(maxsize=4)
def _area_lookup(data_dir: str) -> AreaLookup:
    return AreaLookup(Path(data_dir) / "mangosd/extracted-data")


def _data_dir(value: str | Path | None = None) -> str | None:
    if value is not None:
        return os.path.expanduser(os.fspath(value))
    return os.environ.get("WOWSWARM_DATA_DIR") or os.environ.get("WOWSWARM_DASHBOARD_DATA_DIR")


def _lookup(data_dir: str | Path | None = None) -> AreaLookup | None:
    data_dir = _data_dir(data_dir)
    if not data_dir:
        return None
    lookup = _area_lookup(data_dir)
    return lookup if lookup.areas or lookup.frames else None


def _art_dir(data_dir: str | Path | None = None) -> Path | None:
    if explicit := os.environ.get("WOWSWARM_DASHBOARD_ART_DIR"):
        return Path(explicit)
    data_dir = _data_dir(data_dir)
    if data_dir:
        return Path(data_dir) / "dashboard" / "zone-art"
    return None


def _art_path(
    map_id: int, area_id: int, *, data_dir: str | Path | None = None
) -> Path | None:
    art_dir = _art_dir(data_dir)
    path = art_dir / f"{map_id}-{area_id}.jpg" if art_dir else None
    return path if path is not None and path.is_file() else None


def _position(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    if not all(isinstance(value.get(axis), (int, float)) for axis in ("x", "y", "z")):
        return None
    return {
        axis: round(float(value[axis]), 2)
        for axis in ("x", "y", "z")
    } | ({"o": round(float(value["o"]), 4)} if isinstance(value.get("o"), (int, float)) else {})


def _route_points(client_state: dict, route: list[dict] | None) -> list[dict]:
    me = client_state.get("me") or {}
    map_id = me.get("map")
    source = route
    if source is None:
        spatial = client_state.get("spatial") or {}
        source = list(reversed(spatial.get("recent_waypoints") or []))
    points = []
    for item in source:
        if not isinstance(item, dict) or item.get("map") != map_id:
            continue
        position = _position(item.get("position") or item)
        if position is None:
            continue
        points.append({"map": map_id, **position, "t": item.get("t")})
    return points[-MAX_ROUTE_POINTS:]


def _project(frame: WorldMapArea, position: dict) -> dict | None:
    width = frame.left - frame.right
    height = frame.top - frame.bottom
    if width <= 0 or height <= 0:
        return None
    west_east = (frame.left - position["y"]) / width
    north_south = (frame.top - position["x"]) / height
    if not (-0.001 <= west_east <= 1.001 and -0.001 <= north_south <= 1.001):
        return None
    west_east = min(1.0, max(0.0, west_east))
    north_south = min(1.0, max(0.0, north_south))
    return {
        "west_east": round(west_east, 3),
        "north_south": round(north_south, 3),
        "percent": [round(west_east * 100, 1), round(north_south * 100, 1)],
        "world": position,
    }


def _frame_bounds(frame: WorldMapArea | None) -> dict | None:
    if frame is None:
        return None
    return {
        "left": frame.left,
        "right": frame.right,
        "top": frame.top,
        "bottom": frame.bottom,
    }


def _quest_sightings(client_state: dict) -> list[dict]:
    spatial = client_state.get("spatial") or {}
    sightings = []
    for quest_id, items in (spatial.get("quest_sightings") or {}).items():
        for item in items or []:
            if not isinstance(item, dict) or _position(item.get("position")) is None:
                continue
            sightings.append(
                {
                    "quest_id": quest_id,
                    "name": item.get("name"),
                    "entry": item.get("entry"),
                    "type": item.get("type"),
                    "yards": item.get("yards"),
                    "bearing": item.get("bearing"),
                    "position": _position(item.get("position")),
                }
            )
    return sightings[:24]


def _project_points(
    frame: WorldMapArea | None,
    points: list[dict],
    *,
    extra: dict | None = None,
) -> list[dict]:
    if frame is None:
        return []
    projected = []
    for point in points:
        position = _position(point.get("position") or point)
        if position is None:
            continue
        coords = _project(frame, position)
        if coords is None:
            continue
        projected.append({**(extra or {}), **(point if "position" in point else {}), **coords})
    return projected


def _discovered_areas(lookup: AreaLookup | None, map_id: int | None, flags: list[int]) -> list[str]:
    if lookup is None or map_id is None:
        return []
    names = []
    for flag in flags:
        area = lookup.by_flag.get((map_id, flag))
        if area is not None and area.name and area.name not in names:
            names.append(area.name)
    return names[:40]


def _discovered_zones(lookup: AreaLookup | None, map_id: int | None, flags: list[int]) -> list[str]:
    if lookup is None or map_id is None:
        return []
    names = []
    for flag in flags:
        area = lookup.by_flag.get((map_id, flag))
        zone = lookup.zone_of(area) if area is not None else None
        if zone is not None and zone.name and zone.name not in names:
            names.append(zone.name)
    return names[:40]


def _discovered_subzones(
    lookup: AreaLookup | None,
    map_id: int | None,
    zone_id: int | None,
    allowed_area_ids: set[int],
) -> list[str]:
    if lookup is None or map_id is None or zone_id is None:
        return []
    names = []
    for area_id in allowed_area_ids:
        area = lookup.areas.get(area_id)
        if area is None or area.map != map_id or not area.name or area.id == zone_id:
            continue
        zone = lookup.zone_of(area)
        if zone is not None and zone.id == zone_id and area.name not in names:
            names.append(area.name)
    return sorted(names)[:40]


def _discovered_zone_locations(
    lookup: AreaLookup | None,
    map_id: int | None,
    allowed_zone_ids: set[int],
    world_frame: WorldMapArea | None = None,
) -> list[dict]:
    if lookup is None or map_id is None:
        return []
    zones = []
    for (frame_map, area_id), frame in sorted(lookup.frames.items()):
        if frame_map != map_id or not area_id or area_id not in allowed_zone_ids:
            continue
        area = lookup.areas.get(area_id)
        entry = {"zone_id": area_id, "name": area.name if area else str(area_id)}
        if world_frame is not None:
            projected = _project(
                world_frame,
                {
                    "x": (frame.top + frame.bottom) / 2,
                    "y": (frame.left + frame.right) / 2,
                    "z": 0.0,
                },
            )
            if projected is not None:
                entry["percent"] = projected["percent"]
        zones.append(entry)
    return zones[:60]


def _subzone_locations(
    lookup: AreaLookup | None,
    map_id: int | None,
    zone_id: int | None,
    zone_frame: WorldMapArea | None,
    allowed_area_ids: set[int],
) -> list[dict]:
    if lookup is None or map_id is None or zone_id is None or zone_frame is None:
        return []
    data = lookup.zone_map(map_id, zone_id)
    if data is None:
        return []
    runs = list(zip(data["cells"][::2], data["cells"][1::2], strict=True))
    if not runs:
        return []
    columns, rows = data["columns"], data["rows"]
    areas = data["areas"]
    totals: dict[int, list[float]] = {}
    run_index = 0
    value, remaining = runs[0]
    for row in range(rows):
        for column in range(columns):
            while remaining == 0:
                run_index += 1
                value, remaining = runs[run_index]
            if value:
                area = areas[value - 1]
                area_id = int(area["id"])
                if (
                    area.get("inside")
                    and area_id != zone_id
                    and area_id in allowed_area_ids
                    and area.get("name")
                ):
                    totals.setdefault(area_id, [0.0, 0.0, 0.0])
                    totals[area_id][0] += (column + 0.5) / columns * 100
                    totals[area_id][1] += (row + 0.5) / rows * 100
                    totals[area_id][2] += 1
            remaining -= 1
    locations = []
    for area_id, (total_x, total_y, count) in totals.items():
        area = lookup.areas.get(area_id)
        name = area.name if area and area.name else str(area_id)
        locations.append(
            {
                "area_id": area_id,
                "name": name,
                "percent": [round(total_x / count, 1), round(total_y / count, 1)],
                "cells": int(count),
            }
        )
    return sorted(locations, key=lambda item: (item["name"], item["area_id"]))[:40]


def build_map_view(
    client_state: dict,
    *,
    route: list[dict] | None = None,
    data_dir: str | Path | None = None,
) -> dict:
    """Describe the current zone and continent frames using client-only observations."""
    me = client_state.get("me") or {}
    position = _position(me.get("position"))
    map_id = me.get("map") if isinstance(me.get("map"), int) else None
    spatial = client_state.get("spatial") or {}
    flags = spatial.get("explored_area_flags") or []
    lookup = _lookup(data_dir)
    location = lookup.locate(map_id, position) if lookup is not None and position else None
    zone_id = location.get("zone_id") if location else None
    zone_frame = (
        lookup.frames.get((map_id, zone_id))
        if lookup and map_id is not None and zone_id is not None
        else None
    )
    world_frame = lookup.frames.get((map_id, 0)) if lookup and map_id is not None else None
    points = _route_points(client_state, route)
    sightings = _quest_sightings(client_state)
    discovered_areas = spatial.get("discovered_areas") or _discovered_areas(
        lookup, map_id, flags
    )
    discovered_zones = _discovered_zones(lookup, map_id, flags)
    flagged_area_ids = {
        area.id
        for flag in flags
        if (area := lookup.by_flag.get((map_id, flag))) is not None
    } if lookup is not None and map_id is not None else set()
    current_area_id = location.get("area_id") if location else None
    visible_area_ids = set(flagged_area_ids)
    if current_area_id is not None:
        visible_area_ids.add(int(current_area_id))
    discovered_zone_ids = {
        zone.id
        for flag in flags
        if (area := lookup.by_flag.get((map_id, flag))) is not None
        and (zone := lookup.zone_of(area)) is not None
    } if lookup is not None and map_id is not None else set()
    if zone_id is not None:
        discovered_zone_ids.add(int(zone_id))

    zone_map = {
        "available": zone_frame is not None,
        "map": map_id,
        "zone_id": zone_id,
        "name": location.get("zone") if location else None,
        "subzone": location.get("subzone") if location else None,
        "bounds": _frame_bounds(zone_frame),
        "position": _project(zone_frame, position) if zone_frame and position else None,
        "discovered_subzones": _discovered_subzones(
            lookup, map_id, zone_id, flagged_area_ids
        ),
        "subzones": _subzone_locations(
            lookup, map_id, zone_id, zone_frame, visible_area_ids
        ),
        "discovered_areas": discovered_areas,
        "visited_points": _project_points(zone_frame, points),
        "quest_sightings": _project_points(
            zone_frame, sightings, extra={"kind": "quest_sighting"}
        ),
        "map_art_available": bool(
            map_id is not None
            and zone_id
            and _art_path(map_id, zone_id, data_dir=data_dir)
        ),
    }
    world_map = {
        "available": world_frame is not None,
        "map": map_id,
        "continent": CONTINENT_NAMES.get(map_id, f"Map {map_id}" if map_id is not None else None),
        "bounds": _frame_bounds(world_frame),
        "position": _project(world_frame, position) if world_frame and position else None,
        "discovered_zone_locations": _discovered_zone_locations(
            lookup, map_id, discovered_zone_ids, world_frame
        ),
        "discovered_zones": discovered_zones,
        "visited_points": _project_points(world_frame, points),
        "quest_sightings": _project_points(
            world_frame, sightings, extra={"kind": "quest_sighting"}
        ),
        "map_art_available": bool(map_id is not None and _art_path(map_id, 0, data_dir=data_dir)),
    }
    return {
        "map": map_id,
        "position": position,
        "location": location,
        "discovered_areas": discovered_areas,
        "discovered_zones": discovered_zones,
        "minimap": {
            "orientation": "north-up",
            "center": position,
            "recent_waypoints": spatial.get("recent_waypoints") or [],
            "quest_sightings": spatial.get("quest_sightings") or {},
        },
        "zone_map": zone_map,
        "world_map": world_map,
    }


def _ascii(value: object) -> str:
    return str(value).encode("ascii", "replace").decode("ascii")


def _area_color(area: dict | None) -> tuple[int, int, int]:
    if not area:
        return (207, 220, 220)
    if not area.get("inside"):
        return (220, 222, 218)
    if area.get("id") == area.get("zone_id"):
        return (236, 230, 211)
    hue = (int(area.get("id") or 0) * 137.508) % 360
    red, green, blue = colorsys.hls_to_rgb(hue / 360, 0.76, 0.28)
    return round(red * 255), round(green * 255), round(blue * 255)


def _png_url(image: Image.Image) -> str:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _draw_route(
    draw: ImageDraw.ImageDraw,
    points: list[dict],
    *,
    x0: int,
    y0: int,
    width: int,
    height: int,
) -> None:
    pixels = []
    for point in points:
        coords = point.get("percent")
        if not isinstance(coords, list) or len(coords) != 2:
            continue
        pixels.append((x0 + coords[0] / 100 * width, y0 + coords[1] / 100 * height))
    if len(pixels) > 1:
        draw.line(pixels, fill="#477a84", width=3)
    for x, y in pixels:
        draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill="#477a84", outline="#16202a")


def _draw_sightings(
    draw: ImageDraw.ImageDraw,
    points: list[dict],
    *,
    x0: int,
    y0: int,
    width: int,
    height: int,
) -> None:
    for point in points:
        coords = point.get("percent")
        if not isinstance(coords, list) or len(coords) != 2:
            continue
        x = x0 + coords[0] / 100 * width
        y = y0 + coords[1] / 100 * height
        draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill="#b77d36", outline="white")


def _draw_character(
    draw: ImageDraw.ImageDraw,
    projected: dict | None,
    position: dict | None,
    *,
    x0: int,
    y0: int,
    width: int,
    height: int,
) -> None:
    if projected is None or position is None:
        return
    coords = projected.get("percent")
    if not isinstance(coords, list) or len(coords) != 2:
        return
    x = x0 + coords[0] / 100 * width
    y = y0 + coords[1] / 100 * height
    draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill="#f1faff", outline="#16202a", width=2)
    facing = float(position.get("o") or 0.0)
    tip = (x - 15 * math.sin(facing), y - 15 * math.cos(facing))
    draw.line(((x, y), tip), fill="#f1faff", width=3)


def zone_map_url(
    client_state: dict,
    *,
    route: list[dict] | None = None,
    data_dir: str | Path | None = None,
) -> str | None:
    """Render the current zone map, using client map art when present."""
    view = build_map_view(client_state, route=route, data_dir=data_dir)
    zone = view["zone_map"]
    lookup = _lookup(data_dir)
    map_id, zone_id = zone.get("map"), zone.get("zone_id")
    if lookup is None or not zone.get("available") or map_id is None or zone_id is None:
        return None
    width, map_height, header, footer = 512, 342, 22, 20
    map_image = None
    if art := _art_path(map_id, zone_id, data_dir=data_dir):
        try:
            with Image.open(art) as source:
                map_image = source.convert("RGB").resize(
                    (width, map_height), Image.Resampling.LANCZOS
                )
        except OSError:
            map_image = None
    if map_image is None:
        data = lookup.zone_map(map_id, zone_id)
        if data is None:
            return None
        map_image = Image.new("RGB", (width, map_height), "#cfdcdc")
        draw = ImageDraw.Draw(map_image)
        columns, rows = data["columns"], data["rows"]
        cells = []
        for value, count in zip(data["cells"][::2], data["cells"][1::2], strict=True):
            cells.extend([value] * count)
        for row in range(rows):
            y0 = round(row * map_height / rows)
            y1 = round((row + 1) * map_height / rows)
            for column in range(columns):
                value = cells[row * columns + column]
                area = data["areas"][value - 1] if value else None
                x0 = round(column * width / columns)
                x1 = round((column + 1) * width / columns)
                draw.rectangle((x0, y0, x1, y1), fill=_area_color(area))
    image = Image.new("RGB", (width, header + map_height + footer), "#16202a")
    image.paste(map_image, (0, header))
    draw = ImageDraw.Draw(image)
    _draw_route(
        draw,
        zone["visited_points"],
        x0=0,
        y0=header,
        width=width,
        height=map_height,
    )
    _draw_sightings(
        draw,
        zone["quest_sightings"],
        x0=0,
        y0=header,
        width=width,
        height=map_height,
    )
    _draw_character(
        draw,
        zone["position"],
        view.get("position"),
        x0=0,
        y0=header,
        width=width,
        height=map_height,
    )
    title = f"ZONE MAP: {zone.get('name') or map_id} | {zone.get('subzone') or ''}".rstrip(" |")
    draw.text((7, 5), _ascii(title), fill="#f1faff")
    draw.text(
        (7, header + map_height + 4),
        _ascii("White: you  Blue: visited  Gold: sightings  Coordinates: zone percent"),
        fill="#d2dce4",
    )
    return _png_url(image)


def world_map_url(
    client_state: dict,
    *,
    route: list[dict] | None = None,
    data_dir: str | Path | None = None,
) -> str | None:
    """Render both continents, marking only this character's visited positions."""
    lookup = _lookup(data_dir)
    if lookup is None:
        return None
    map_ids = [0, 1]
    map_ids.extend(
        sorted({map_id for map_id, area_id in lookup.frames if area_id == 0} - set(map_ids))
    )
    panels = []
    for map_id in map_ids:
        frame = lookup.frames.get((map_id, 0))
        art = _art_path(map_id, 0, data_dir=data_dir)
        if frame is not None or art is not None:
            panels.append((map_id, frame, art))
    if not panels:
        return None

    view = build_map_view(client_state, route=route, data_dir=data_dir)
    points = _route_points(client_state, route)
    sightings = _quest_sightings(client_state)
    current_map = view.get("map")
    current_position = view.get("position")
    panel_width, panel_height, header = 400, 267, 22
    image = Image.new("RGB", (panel_width * len(panels), panel_height + header), "#16202a")
    draw = ImageDraw.Draw(image)
    for index, (map_id, frame, art) in enumerate(panels):
        x0 = index * panel_width
        y0 = header
        if art:
            try:
                with Image.open(art) as source:
                    panel = source.convert("RGB").resize(
                        (panel_width, panel_height), Image.Resampling.LANCZOS
                    )
                image.paste(panel, (x0, y0))
            except OSError:
                draw.rectangle(
                    (x0, y0, x0 + panel_width, y0 + panel_height), fill="#20313f"
                )
        else:
            draw.rectangle(
                (x0, y0, x0 + panel_width, y0 + panel_height), fill="#20313f"
            )
        if frame is not None:
            for offset in range(1, 4):
                sx = x0 + round(panel_width * offset / 4)
                sy = y0 + round(panel_height * offset / 4)
                draw.line((sx, y0, sx, y0 + panel_height), fill="#2d4254")
                draw.line((x0, sy, x0 + panel_width, sy), fill="#2d4254")
            map_points = [point for point in points if point.get("map") == map_id]
            projected = _project_points(frame, map_points)
            map_sightings = [
                point
                for point in sightings
                if _project(frame, point["position"]) is not None
            ]
            projected_sightings = _project_points(
                frame, map_sightings, extra={"kind": "quest_sighting"}
            )
            _draw_route(draw, projected, x0=x0, y0=y0, width=panel_width, height=panel_height)
            _draw_sightings(
                draw,
                projected_sightings,
                x0=x0,
                y0=y0,
                width=panel_width,
                height=panel_height,
            )
            if current_map == map_id and current_position is not None:
                _draw_character(
                    draw,
                    _project(frame, current_position),
                    current_position,
                    x0=x0,
                    y0=y0,
                    width=panel_width,
                    height=panel_height,
                )
        name = CONTINENT_NAMES.get(map_id, f"Map {map_id}")
        draw.text((x0 + 7, 5), _ascii(f"WORLD MAP: {name}"), fill="#f1faff")
    return _png_url(image)
