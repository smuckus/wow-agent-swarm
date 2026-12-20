"""Read terrain area labels from local extracted data; never contact the world.

The z1.4 map layout and cell indexing are documented by VMaNGOS's GridMapDefines.h
and GridMap::getArea (core commit 89a0aefe4dcf3d2de292bdff3b90391aaab3ecea).
Only the 8/520-byte area section is read; height/collision data is not loaded.
Terrain labels do not include WMO (building/interior) area overrides.
Zone-map bounds come from WorldMapArea.dbc, the same frame the in-game zone map uses.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# VMaNGOS's SIZE_OF_GRIDS (533.33333f), rounded to the same float32 value.
GRID_SIZE = struct.unpack("<f", struct.pack("<f", 533.33333))[0]


@dataclass(frozen=True)
class Area:
    id: int
    map: int
    parent: int
    flag: int
    name: str


def read_areas(path: Path) -> dict[int, Area]:
    """Read 1.12.1 AreaTable.dbc; all game data remains outside the repository."""
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    if magic != b"WDBC" or fields != 25 or size != 100:
        raise ValueError("expected a 1.12.1 AreaTable.dbc")
    strings = 20 + count * size
    if strings + string_size != len(data):
        raise ValueError("truncated or inconsistent AreaTable.dbc")
    areas = {}
    for index in range(count):
        row = struct.unpack_from("<25I", data, 20 + index * size)
        # Eight localized strings begin at column 11; prefer the first available.
        name = ""
        for offset in row[11:19]:
            if offset >= string_size:
                raise ValueError("invalid area name offset")
            end = data.find(b"\0", strings + offset)
            if end == -1:
                raise ValueError("unterminated area name")
            name = data[strings + offset : end].decode("utf-8")
            if name:
                break
        areas[row[0]] = Area(row[0], row[1], row[2], row[3], name)
    return areas


@dataclass(frozen=True)
class WorldMapArea:
    map: int
    area: int
    left: float  # largest world Y (west edge)
    right: float  # smallest world Y (east edge)
    top: float  # largest world X (north edge)
    bottom: float  # smallest world X (south edge)


def read_world_map_areas(path: Path) -> dict[tuple[int, int], WorldMapArea]:
    """Read 1.12.1 WorldMapArea.dbc rows keyed by (map, zone area ID); area 0 is a continent."""
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    if magic != b"WDBC" or fields != 8 or size != 32:
        raise ValueError("expected a 1.12.1 WorldMapArea.dbc")
    if 20 + count * size + string_size != len(data):
        raise ValueError("truncated or inconsistent WorldMapArea.dbc")
    rows = {}
    for index in range(count):
        _, map_id, area_id, _, left, right, top, bottom = struct.unpack_from(
            "<4I4f", data, 20 + index * size
        )
        # Reject empty or non-finite frames.
        finite = all(math.isfinite(v) for v in (left, right, top, bottom))
        if finite and left > right and top > bottom:
            rows[(map_id, area_id)] = WorldMapArea(map_id, area_id, left, right, top, bottom)
    return rows


# Zone maps sample the 16-per-tile area cells (about 33 yards) and never exceed this.
MAX_ZONE_COLUMNS = 320


class AreaLookup:
    def __init__(self, root: Path):
        self.root = root
        try:
            self.areas = read_areas(root / "5875/dbc/AreaTable.dbc")
        except (OSError, ValueError, struct.error):
            self.areas = {}
        self.by_flag = {(area.map, area.flag): area for area in self.areas.values()}
        try:
            self.frames = read_world_map_areas(root / "5875/dbc/WorldMapArea.dbc")
        except (OSError, ValueError, struct.error):
            self.frames = {}
        # Per-instance cache: 256 tiles take ~128 KiB; no open files are retained.
        self.tile = lru_cache(maxsize=256)(self._tile)
        # A sampled zone is at most ~100 KiB of run-length JSON.
        self.zone_map = lru_cache(maxsize=16)(self._zone_map)

    def _tile(self, map_id: int, tile_x: int, tile_y: int) -> tuple[int, tuple[int, ...]] | None:
        path = self.root / "maps" / f"{map_id:03}{tile_x:02}{tile_y:02}.map"
        try:
            with path.open("rb") as file:
                magic, version, offset, size, *_ = struct.unpack("<4s4s8I", file.read(40))
                if magic != b"MAPS" or version != b"z1.4" or not 40 <= offset <= 4096:
                    return None
                if size not in (8, 520):
                    return None
                file.seek(offset)
                magic, flags, default = struct.unpack("<4sHH", file.read(8))
                if magic != b"AREA" or flags & ~1:
                    return None
                if flags & 1:
                    return default, ()
                if size != 520:
                    return None
                return default, struct.unpack("<256H", file.read(512))
        except (OSError, ValueError, struct.error):
            return None

    def flag(self, map_id: int, x: float, y: float) -> int | None:
        grid_x, grid_y = 32 - x / GRID_SIZE, 32 - y / GRID_SIZE
        if not 0 <= grid_x < 64 or not 0 <= grid_y < 64:
            return None
        tile = self.tile(map_id, int(grid_x), int(grid_y))
        if tile is None:
            return None
        default, cells = tile
        return cells[(int(16 * grid_x) & 15) * 16 + (int(16 * grid_y) & 15)] if cells else default

    def zone_of(self, area: Area) -> Area | None:
        zone = area
        visited = {area.id}
        while zone.parent:
            if zone.parent in visited or zone.parent not in self.areas:
                return None
            visited.add(zone.parent)
            zone = self.areas[zone.parent]
        return zone

    def _zone_map(self, map_id: int, zone_id: int) -> dict | None:
        """Sample terrain areas across a zone's world-map frame, row-major, north-up.

        cells is run-length encoded [value, count, ...]; value 0 means no area
        data and value k means areas[k - 1]. Neighboring zones are included so
        the map shows its surroundings, flagged inside=False.
        """
        frame = self.frames.get((map_id, zone_id))
        zone = self.areas.get(zone_id)
        if frame is None or zone is None or not zone_id:
            return None
        cell = GRID_SIZE / 16
        width, height = frame.left - frame.right, frame.top - frame.bottom
        columns = max(1, min(MAX_ZONE_COLUMNS, math.ceil(width / cell)))
        rows = max(1, round(columns * height / width))
        indices: dict[int | None, int] = {None: 0}
        areas: list[dict] = []
        runs: list[int] = []
        last, count = -1, 0
        for row in range(rows):
            x = frame.top - (row + 0.5) * height / rows
            for column in range(columns):
                flag = self.flag(map_id, x, frame.left - (column + 0.5) * width / columns)
                value = indices.get(flag)
                if value is None:
                    area = self.by_flag.get((map_id, flag))
                    parent = self.zone_of(area) if area else None
                    if parent is None:
                        value = 0
                    else:
                        areas.append(
                            {
                                "id": area.id,
                                "name": area.name,
                                "zone_id": parent.id,
                                "zone": parent.name,
                                "inside": parent.id == zone_id,
                            }
                        )
                        value = len(areas)
                    indices[flag] = value
                if value == last:
                    count += 1
                else:
                    if count:
                        runs += (last, count)
                    last, count = value, 1
        runs += (last, count)
        if not any(area["inside"] for area in areas):
            return None
        return {
            "map": map_id,
            "zone_id": zone_id,
            "name": zone.name,
            "bounds": {
                "left": frame.left,
                "right": frame.right,
                "top": frame.top,
                "bottom": frame.bottom,
            },
            "columns": columns,
            "rows": rows,
            "cells": runs,
            "areas": areas,
        }

    def locate(self, map_id: int | None, position: dict | None) -> dict | None:
        if not self.areas or map_id is None or position is None:
            return None
        x, y = position["x"], position["y"]
        if not math.isfinite(x) or not math.isfinite(y):
            return None
        flag = self.flag(map_id, x, y)
        if flag is None:
            return None
        area = self.by_flag.get((map_id, flag))
        if area is None:
            return None
        zone = self.zone_of(area)
        if zone is None:
            return None
        return {
            "zone": zone.name or None,
            "zone_id": zone.id,
            "subzone": area.name if area.id != zone.id else None,
            "area_id": area.id,
            "source": "terrain",
        }

    def coordinates_for_name(self, name: str, *, map_id: int | None = None) -> dict | None:
        """Return a representative terrain coordinate for a named area."""
        wanted = " ".join(str(name or "").replace("_", " ").split()).casefold()
        if not wanted or not self.areas:
            return None
        matches = [
            area
            for area in self.areas.values()
            if area.name.strip().casefold() == wanted
            and (map_id is None or area.map == int(map_id))
        ]
        for area in sorted(matches, key=lambda item: item.id):
            zone = self.zone_of(area)
            if zone is None:
                continue
            sampled = self.zone_map(area.map, zone.id)
            if sampled is None:
                continue
            bounds = sampled["bounds"]
            columns = int(sampled["columns"])
            rows = int(sampled["rows"])
            width = float(bounds["left"]) - float(bounds["right"])
            height = float(bounds["top"]) - float(bounds["bottom"])
            if columns <= 0 or rows <= 0 or width <= 0.0 or height <= 0.0:
                continue
            cell_width = width / columns
            cell_height = height / rows
            total_x = 0.0
            total_y = 0.0
            count = 0
            offset = 0
            runs = sampled["cells"]
            for index in range(0, len(runs), 2):
                value = int(runs[index])
                run = int(runs[index + 1])
                matched = False
                if value > 0:
                    entry = sampled["areas"][value - 1]
                    matched = entry["id"] == area.id or (
                        area.id == zone.id and entry["zone_id"] == zone.id
                    )
                if matched:
                    for flat in range(offset, offset + run):
                        row, column = divmod(flat, columns)
                        total_x += float(bounds["top"]) - (row + 0.5) * cell_height
                        total_y += float(bounds["left"]) - (column + 0.5) * cell_width
                        count += 1
                offset += run
            if count:
                return {
                    "map_id": area.map,
                    "area_id": area.id,
                    "zone_id": zone.id,
                    "name": area.name,
                    "position": {
                        "x": round(total_x / count, 2),
                        "y": round(total_y / count, 2),
                        "z": 0.0,
                    },
                }
        return None
