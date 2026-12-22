"""Compose the stock map using the character's server-reported exploration flags."""

import base64
import io
import json
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from PIL import Image, ImageDraw

from wowswarm.config import load_env
from wowswarm.perception.map_views import _art_dir, _lookup


def compose_player_map(bundle_path: Path, explored: set[int]) -> Image.Image:
    with ZipFile(bundle_path) as bundle:
        layers = json.loads(bundle.read("layers.json"))
        with Image.open(io.BytesIO(bundle.read("base.png"))) as base:
            image = base.convert("RGBA")
        for layer in layers:
            if explored.isdisjoint(layer["flags"]):
                continue
            for member, left, top in layer["tiles"]:
                with Image.open(io.BytesIO(bundle.read(member))) as tile:
                    image.alpha_composite(tile.convert("RGBA"), dest=(left, top))
    return image


def player_map_inputs(
    character: dict, flags: list[int], origin: tuple, waypoints: list[dict] | None = None,
    traversed: list[tuple[int, int]] | None = None,
) -> list[tuple[dict, str]]:
    data_dir = load_env().get("WOWSWARM_DATA_DIR")
    lookup, art_dir = _lookup(data_dir), _art_dir(data_dir)
    zone = (character.get("location") or {}).get("zone_id")
    map_id = character["map_id"]
    if lookup is None or art_dir is None or not zone:
        return []
    images = []
    for area, kind in ((zone, "zone"), (0, "continent")):
        frame = lookup.frames.get((map_id, area))
        if frame is None:
            continue
        path = art_dir / f"{map_id}-{area}.player-map.zip"
        try:
            image = compose_player_map(path, set(flags))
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
            image, bounds = _marked_zone(
                image, bounds, character["position"], origin, waypoints, traversed or [],
            )
        else:
            image.thumbnail((640, 430), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=87)
        url = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        images.append((bounds, url))
    return images if images and images[0][0]["image"] == "zone" else []


def _marked_zone(image, bounds, position, origin, waypoints, traversed):
    north = position["x"] - origin[0]
    west = position["y"] - origin[1]
    top, bottom = bounds["north_top_yards"], bounds["north_bottom_yards"]
    left, right = bounds["west_left_yards"], bounds["west_right_yards"]
    north_top, north_bottom = min(north + 200, top), max(north - 200, bottom)
    west_left, west_right = min(west + 200, left), max(west - 200, right)
    image = image.transform(
        (480, 480), Image.Transform.EXTENT, (
            (left - west_left) / (left - right) * image.width,
            (top - north_top) / (top - bottom) * image.height,
            (left - west_right) / (left - right) * image.width,
            (top - north_bottom) / (top - bottom) * image.height,
        ), Image.Resampling.BICUBIC,
    )
    bounds.update(north_top_yards=round(north_top), north_bottom_yards=round(north_bottom),
                  west_left_yards=round(west_left), west_right_yards=round(west_right))
    def project(north, west):
        return ((west_left - west) / (west_left - west_right) * image.width,
                (north_top - north) / (north_top - north_bottom) * image.height)

    if traversed:
        overlay = Image.new("RGBA", image.size)
        trail = ImageDraw.Draw(overlay)
        for x, y in traversed:
            north, west = x - origin[0], y - origin[1]
            top_left = project(north + 12.5, west + 12.5)
            bottom_right = project(north - 12.5, west - 12.5)
            trail.rectangle((*top_left, *bottom_right), fill=(54, 201, 215, 85))
        image.alpha_composite(overlay)
    draw = ImageDraw.Draw(image)
    for point in [{"north": north, "west": west, "number": "You"}, *waypoints]:
        x, y = project(point["north"], point["west"])
        label = str(point["number"])
        draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill="#142120", outline="#ffd169")
        draw.text((x, y), label, anchor="mm", fill="white")
    return image, bounds
