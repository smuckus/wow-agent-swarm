"""Compose the stock map using the character's server-reported exploration flags."""

import base64
import io
from zipfile import BadZipFile

from PIL import Image, ImageChops, ImageDraw

from wowswarm.config import load_env
from wowswarm.dashboard.player_map import compose_player_map
from wowswarm.perception.map_views import _art_dir, _lookup


def player_map_inputs(
    character: dict,
    flags: list[int],
    origin: tuple,
    waypoints: list[dict] | None = None,
    traversed: list[tuple[int, int]] | None = None,
    *,
    roads: tuple = (),
    road_view_radius: float = 125,
) -> list[tuple[dict, str]]:
    data_dir = load_env().get("WOWSWARM_DATA_DIR")
    lookup, art_dir = _lookup(data_dir), _art_dir(data_dir)
    zone = (character.get("location") or {}).get("zone_id")
    map_id = character["map_id"]
    if lookup is None or art_dir is None or not zone:
        return []
    images = []
    explored = set(flags)
    for area, kind in ((zone, "zone"), (0, "continent")):
        frame = lookup.frames.get((map_id, area))
        if frame is None:
            continue
        path = art_dir / f"{map_id}-{area}.player-map.zip"
        try:
            image = compose_player_map(path, explored)
        except (OSError, BadZipFile, KeyError, ValueError):
            continue
        bounds = {
            "image": kind,
            "north_top_yards": round(frame.top - origin[0]),
            "north_bottom_yards": round(frame.bottom - origin[0]),
            "west_left_yards": round(frame.left - origin[1]),
            "west_right_yards": round(frame.right - origin[1]),
        }
        if kind == "zone" and waypoints:
            local, local_bounds = _marked_zone(
                image,
                {**bounds, "image": "local"},
                character["position"],
                origin,
                waypoints,
                traversed or [],
                roads,
                road_view_radius,
            )
            images.append((local_bounds, _image_url(local)))
        if kind == "zone" and (roads or traversed):
            north_top, north_bottom = frame.top - origin[0], frame.bottom - origin[0]
            west_left, west_right = frame.left - origin[1], frame.right - origin[1]
            project = _map_project(image, north_top, north_bottom, west_left, west_right)
            _draw_travel_history(image, project, origin, traversed or [])
            _draw_observed_roads(
                image,
                project,
                character["position"],
                origin,
                roads,
                traversed or [],
                road_view_radius,
                width=3,
            )
        if kind == "continent":
            image.thumbnail((640, 430), Image.Resampling.LANCZOS)
        images.append((bounds, _image_url(image)))
    return images if any(bounds["image"] == "zone" for bounds, _ in images) else []


def _image_url(image):
    output = io.BytesIO()
    image.convert("RGB").save(output, "JPEG", quality=87)
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _map_project(image, north_top, north_bottom, west_left, west_right):
    def project(north, west):
        return (
            (west_left - west) / (west_left - west_right) * image.width,
            (north_top - north) / (north_top - north_bottom) * image.height,
        )

    return project


def _draw_observed_roads(image, project, position, origin, roads, traversed, radius, *, width):
    if not roads:
        return
    visible = Image.new("L", image.size)
    coverage = ImageDraw.Draw(visible)

    def box(x, y, half_width):
        north, west = x - origin[0], y - origin[1]
        return (
            *project(north + half_width, west + half_width),
            *project(north - half_width, west - half_width),
        )

    # A nearby lookup can return a long segment. Only show the part in view or
    # within a recorded movement cell, including on the wider zone map.
    coverage.ellipse(box(position["x"], position["y"], radius), fill=255)
    for x, y in traversed:
        coverage.rectangle(box(x, y, 12.5), fill=255)

    stroke = Image.new("L", image.size)
    draw = ImageDraw.Draw(stroke)
    for points in roads:
        draw.line(
            [project(x - origin[0], y - origin[1]) for x, y in points],
            fill=255,
            width=width,
            joint="curve",
        )
    clipped = ImageChops.multiply(stroke, visible)
    image.paste("#d11eab", (0, 0), clipped)


def _draw_travel_history(image, project, origin, traversed):
    if not traversed:
        return
    overlay = Image.new("RGBA", image.size)
    trail = ImageDraw.Draw(overlay)
    for x, y in traversed:
        north, west = x - origin[0], y - origin[1]
        top_left = project(north + 12.5, west + 12.5)
        bottom_right = project(north - 12.5, west - 12.5)
        trail.rectangle((*top_left, *bottom_right), fill=(54, 201, 215, 110))
    image.alpha_composite(overlay)


def _marked_zone(image, bounds, position, origin, waypoints, traversed, roads, road_view_radius):
    north = position["x"] - origin[0]
    west = position["y"] - origin[1]
    top, bottom = bounds["north_top_yards"], bounds["north_bottom_yards"]
    left, right = bounds["west_left_yards"], bounds["west_right_yards"]
    north_top, north_bottom = min(north + 200, top), max(north - 200, bottom)
    west_left, west_right = min(west + 200, left), max(west - 200, right)
    image = image.transform(
        (480, 480),
        Image.Transform.EXTENT,
        (
            (left - west_left) / (left - right) * image.width,
            (top - north_top) / (top - bottom) * image.height,
            (left - west_right) / (left - right) * image.width,
            (top - north_bottom) / (top - bottom) * image.height,
        ),
        Image.Resampling.BICUBIC,
    )
    bounds.update(
        north_top_yards=round(north_top),
        north_bottom_yards=round(north_bottom),
        west_left_yards=round(west_left),
        west_right_yards=round(west_right),
    )

    project = _map_project(image, north_top, north_bottom, west_left, west_right)

    _draw_travel_history(image, project, origin, traversed)
    _draw_observed_roads(
        image, project, position, origin, roads, traversed, road_view_radius, width=5
    )
    draw = ImageDraw.Draw(image)
    for point in [{"north": north, "west": west, "number": "You"}, *waypoints]:
        x, y = project(point["north"], point["west"])
        label = str(point["number"])
        draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill="#142120", outline="#ffd169")
        draw.text((x, y), label, anchor="mm", fill="white")
    return image, bounds
