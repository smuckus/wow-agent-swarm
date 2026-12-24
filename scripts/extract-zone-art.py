#!/usr/bin/env python3
"""Compose the client's zone map art for the dashboard, from the user's own MPQs.

    scripts/server zone-art
    # or: uv run --with mpyq --with pillow python scripts/extract-zone-art.py DATA_DIR OUT_DIR

DATA_DIR holds the client's MPQ archives (scripts/server extract copies them to
$WOWSWARM_DATA_DIR/mangosd/client-data/Data). OUT_DIR must be private storage
outside the repository (REQUIREMENTS.md R24): this art is client data.

Each zone becomes one 1002x668 JPEG, <map>-<zone area ID>.jpg: the 4x3 base tiles
with every WorldMapOverlay region drawn, i.e. the zone map as if fully explored.
Each continent becomes <map>-0.jpg. Every image fills its WorldMapArea.dbc frame,
which the dashboard projects with.
The corresponding .player-map.zip files contain the stock pre-discovery art and
separate overlays keyed by exploration flag, for model input.
Only the stock 1.12.1 archives are read; custom patch-N.MPQ files are ignored.
Archives are opened read-only.
"""

from __future__ import annotations

import io
import json
import math
import os
import struct
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

import mpyq
from PIL import Image

# Highest priority first, as the stock client loads them.
ARCHIVES = ("patch.MPQ", "interface.MPQ", "dbc.MPQ")
WIDTH, HEIGHT = 1002, 668  # visible part of the 1024x768 tile grid


class Archives:
    def __init__(self, data_dir: Path):
        self.archives = [
            mpyq.MPQArchive(str(data_dir / name), listfile=False)
            for name in ARCHIVES
            if (data_dir / name).is_file()
        ]
        if not self.archives:
            raise SystemExit(f"No stock MPQ archives in {data_dir}")

    def read(self, name: str) -> bytes | None:
        for archive in self.archives:
            data = archive.read_file(name)
            if data is not None:
                return data
        return None

    def image(self, name: str) -> Image.Image | None:
        data = self.read(name)
        return Image.open(io.BytesIO(data)).convert("RGBA") if data else None


def dbc_rows(data: bytes, fields: int, layout: str):
    magic, count, columns, size, string_size = struct.unpack_from("<4s4I", data)
    if magic != b"WDBC" or columns != fields or size != fields * 4:
        raise SystemExit("unexpected DBC layout; this script supports 1.12.1 (build 5875)")
    strings = 20 + count * size
    if strings + string_size != len(data):
        raise SystemExit("truncated DBC")

    def text(offset: int) -> str:
        return data[strings + offset : data.index(b"\0", strings + offset)].decode()

    for index in range(count):
        yield struct.unpack_from(layout, data, 20 + index * size), text


def compose(archives: Archives, folder: str, overlays: list[tuple]) -> Image.Image | None:
    root = f"Interface\\WorldMap\\{folder}\\"
    canvas = Image.new("RGBA", (1024, 768), "black")
    for index in range(12):
        tile = archives.image(f"{root}{folder}{index + 1}.blp")
        if tile is None:
            return None
        canvas.paste(tile, (index % 4 * 256, index // 4 * 256))
    for name, width, height, left, top in overlays:
        columns = math.ceil(width / 256)
        for index in range(columns * math.ceil(height / 256)):
            tile = archives.image(f"{root}{name}{index + 1}.blp")
            if tile is not None:
                position = (left + index % columns * 256, top + index // columns * 256)
                canvas.alpha_composite(tile, position)
    return canvas.crop((0, 0, WIDTH, HEIGHT)).convert("RGB")


def write_player_layers(archives, folder, base, overlays, target):
    root = f"Interface\\WorldMap\\{folder}\\"
    manifest = []
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
        try:
            with ZipFile(file, "w") as bundle:
                image = io.BytesIO()
                base.save(image, "PNG")
                bundle.writestr("base.png", image.getvalue())
                for index, (name, width, height, left, top, flags) in enumerate(overlays):
                    if not flags:
                        continue
                    columns = math.ceil(width / 256)
                    entries = []
                    for tile_index in range(columns * math.ceil(height / 256)):
                        tile = archives.image(f"{root}{name}{tile_index + 1}.blp")
                        if tile is None:
                            continue
                        image = io.BytesIO()
                        tile.save(image, "PNG")
                        member = f"{index}-{tile_index}.png"
                        bundle.writestr(member, image.getvalue())
                        entries.append(
                            [
                                member,
                                left + tile_index % columns * 256,
                                top + tile_index // columns * 256,
                            ]
                        )
                    manifest.append({"flags": flags, "tiles": entries})
                bundle.writestr("layers.json", json.dumps(manifest))
            os.chmod(temporary, 0o644)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def main(data_dir: Path, out_dir: Path) -> None:
    archives = Archives(data_dir)
    zones = {}
    area_dbc = archives.read("DBFilesClient\\WorldMapArea.dbc")
    overlay_dbc = archives.read("DBFilesClient\\WorldMapOverlay.dbc")
    if area_dbc is None or overlay_dbc is None:
        raise SystemExit("WorldMapArea.dbc or WorldMapOverlay.dbc missing from the archives")
    for (row_id, map_id, area_id, name, *_), text in dbc_rows(area_dbc, 8, "<4I4f"):
        zones[row_id] = (map_id, area_id, text(name), [])  # area 0: a continent
    area_table = archives.read("DBFilesClient\\AreaTable.dbc")
    if area_table is None:
        raise SystemExit("AreaTable.dbc missing from the archives")
    flags_by_area = {row[0]: row[3] for row, _ in dbc_rows(area_table, 25, "<25I")}
    player_overlays = defaultdict(list)
    for row, text in dbc_rows(overlay_dbc, 17, "<17I"):
        _, zone, a, b, c, d, _, _, texture, width, height, left, top = row[:13]
        if zone in zones and text(texture):
            layer = (text(texture), width, height, left, top)
            zones[zone][3].append(layer)
            flags = sorted(
                {flags_by_area[area] for area in (a, b, c, d) if area and area in flags_by_area}
            )
            player_overlays[zone].append((*layer, flags))
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for zone, (map_id, area_id, folder, overlays) in zones.items():
        image = compose(archives, folder, overlays)
        if image is None:
            print(f"skip {folder}: base tiles missing", file=sys.stderr)
            continue
        target = out_dir / f"{map_id}-{area_id}.jpg"
        with tempfile.NamedTemporaryFile(dir=out_dir, suffix=".tmp", delete=False) as file:
            image.save(file, "JPEG", quality=88, optimize=True)
        # Temporary files are private (0600); the dashboard container reads as nobody.
        os.chmod(file.name, 0o644)
        os.replace(file.name, target)
        base = compose(archives, folder, [])
        if base is not None:
            write_player_layers(
                archives,
                folder,
                base,
                player_overlays[zone],
                out_dir / f"{map_id}-{area_id}.player-map.zip",
            )
        written.append(folder)
    print(f"Wrote {len(written)} zone maps to {out_dir}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]))
