"""Compose client maps from the base art and discovered overlays."""

import io
import json
from pathlib import Path
from zipfile import ZipFile

from PIL import Image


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
