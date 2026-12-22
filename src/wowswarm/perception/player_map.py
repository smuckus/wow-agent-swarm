"""Compose the stock map using the character's server-reported exploration flags."""

import base64
import io
import json
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from PIL import Image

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


def player_map_inputs(character: dict, flags: list[int], origin: tuple) -> list[tuple[dict, str]]:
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
        image.thumbnail((896, 600), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=87)
        bounds = {
            "image": kind,
            "north_top_yards": round(frame.top - origin[0]),
            "north_bottom_yards": round(frame.bottom - origin[0]),
            "west_left_yards": round(frame.left - origin[1]),
            "west_right_yards": round(frame.right - origin[1]),
        }
        url = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        images.append((bounds, url))
    return images if images and images[0][0]["image"] == "zone" else []
