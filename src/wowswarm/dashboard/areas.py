"""Read terrain area labels from local extracted data; never contact the world.

The z1.4 map layout and cell indexing are documented by VMaNGOS's GridMapDefines.h
and GridMap::getArea (core commit 89a0aefe4dcf3d2de292bdff3b90391aaab3ecea).
Only the 8/520-byte area section is read; height/collision data is not loaded.
Terrain labels do not include WMO (building/interior) area overrides.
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


class AreaLookup:
    def __init__(self, root: Path):
        self.root = root
        try:
            self.areas = read_areas(root / "5875/dbc/AreaTable.dbc")
        except (OSError, ValueError, struct.error):
            self.areas = {}
        self.by_flag = {(area.map, area.flag): area for area in self.areas.values()}
        # Per-instance cache: 256 tiles take ~128 KiB; no open files are retained.
        self.tile = lru_cache(maxsize=256)(self._tile)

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

    def locate(self, map_id: int | None, position: dict | None) -> dict | None:
        if not self.areas or map_id is None or position is None:
            return None
        x, y = position["x"], position["y"]
        if not math.isfinite(x) or not math.isfinite(y):
            return None
        grid_x, grid_y = 32 - x / GRID_SIZE, 32 - y / GRID_SIZE
        if not 0 <= grid_x < 64 or not 0 <= grid_y < 64:
            return None
        tile = self.tile(map_id, int(grid_x), int(grid_y))
        if tile is None:
            return None
        default, cells = tile
        flag = cells[(int(16 * grid_x) & 15) * 16 + (int(16 * grid_y) & 15)] if cells else default
        area = self.by_flag.get((map_id, flag))
        if area is None:
            return None
        zone = area
        visited = {area.id}
        while zone.parent:
            if zone.parent in visited or zone.parent not in self.areas:
                return None
            visited.add(zone.parent)
            zone = self.areas[zone.parent]
        return {
            "zone": zone.name or None,
            "zone_id": zone.id,
            "subzone": area.name if area.id != zone.id else None,
            "area_id": area.id,
            "source": "terrain",
        }
