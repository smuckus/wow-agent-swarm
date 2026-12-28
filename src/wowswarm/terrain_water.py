"""Local terrain-water checks against extracted VMaNGOS z1.4 map tiles."""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

Point = tuple[float, float, float]
DEEP_WATER_ROUTE = "No safe route through deep water."
CORPSE_WATER_DANGER = "No safe shore is reachable in corpse reclaim range. Choose how to resurrect."
SUBMERGED_RECLAIM = "Move to shore before reclaiming a corpse in deep water."
_GRID_SIZE = struct.unpack("<f", struct.pack("<f", 533.33333))[0]
_MAP_HEADER = struct.Struct("<4s4s8I")
_LIQUID_HEADER = struct.Struct("<4sBBHBBBBf")
_HEIGHT_HEADER = struct.Struct("<4sIff")
_RESOLUTION = 128
_HEIGHT_SAMPLES = 129**2 + 128**2
_WATER_FLAGS = 0x02 | 0x08 | 0x10  # Ocean, water, and deep-water (fatigue) flags.
_DEEP_WATER_YARDS = 2.0
_MAX_SUBMERGED_ESCAPE_YARDS = 45.0


def _grid(x: float, y: float) -> tuple[int, int, float, float] | None:
    grid_x, grid_y = 32 - x / _GRID_SIZE, 32 - y / _GRID_SIZE
    if not (0 <= grid_x < 64 and 0 <= grid_y < 64):
        return None
    tile_x, tile_y = int(grid_x), int(grid_y)
    return tile_x, tile_y, 128 * (grid_x - tile_x), 128 * (grid_y - tile_y)


@dataclass(frozen=True, slots=True)
class _Terrain:
    base: float
    stride: int
    multiplier: float
    samples: bytes
    holes: bytes

    def ground(self, x: float, y: float) -> float | None:
        if not self.stride:
            return self.base
        row, col = int(x), int(y)
        if self.holes:
            hole = struct.unpack_from("<H", self.holes, 2 * ((row // 8) * 16 + col // 8))[0]
            bit = ((row % 8) // 2) * 4 + (col % 8) // 2
            if hole & (1 << bit):
                return None

        def sample(index: int) -> float:
            code = {1: "<B", 2: "<H", 4: "<f"}[self.stride]
            return struct.unpack_from(code, self.samples, index * self.stride)[0]

        corner = row * 129 + col
        x, y = x - row, y - col
        center = sample(129**2 + row * 128 + col)
        # Interpolate across the four terrain triangles that meet at the cell center.
        if x + y < 1 and x > y:
            height = (1 - x - y) * sample(corner) + (x - y) * sample(corner + 129)
            height += 2 * y * center
        elif x + y < 1:
            height = (1 - x - y) * sample(corner) + (y - x) * sample(corner + 1)
            height += 2 * x * center
        elif x > y:
            height = (x - y) * sample(corner + 129) + (x + y - 1) * sample(corner + 130)
            height += 2 * (1 - x) * center
        else:
            height = (y - x) * sample(corner + 1) + (x + y - 1) * sample(corner + 130)
            height += 2 * (1 - y) * center
        return self.base + self.multiplier * height


@dataclass(frozen=True, slots=True)
class _Liquid:
    x_offset: int
    y_offset: int
    width: int
    height: int
    level: float
    flags: int
    cell_flags: bytes
    levels: bytes

    def surface(self, x: float, y: float) -> float | None:
        row, col = int(x), int(y)
        flags = self.cell_flags[(row // 8) * 16 + col // 8] if self.cell_flags else self.flags
        if not flags & _WATER_FLAGS:
            return None
        # Liquid offsets are stored with the map axes transposed.
        row, col = row - self.y_offset, col - self.x_offset
        if not (0 <= row < self.height and 0 <= col < self.width):
            return None
        level = (
            struct.unpack_from("<f", self.levels, 4 * (row * self.width + col))[0]
            if self.levels
            else self.level
        )
        return level if math.isfinite(level) and level > -500 else None


def _terrain(data: bytes, holes: bytes) -> _Terrain | None:
    if not data:
        return None
    magic, flags, base, ceiling = _HEIGHT_HEADER.unpack_from(data)
    if magic != b"MHGT" or flags not in (0, 1, 2, 4):
        return None
    if flags == 1:
        return _Terrain(base, 0, 0, b"", holes)
    stride = {0: 4, 2: 2, 4: 1}[flags]
    samples = data[_HEIGHT_HEADER.size :]
    if len(samples) != _HEIGHT_SAMPLES * stride:
        return None
    return _Terrain(
        base if flags else 0,
        stride,
        (ceiling - base) / (65535 if stride == 2 else 255) if flags else 1,
        samples,
        holes,
    )


def _liquid(data: bytes) -> _Liquid | None:
    if not data:
        return None
    magic, layout, flags, _, offset_x, offset_y, width, height, level = _LIQUID_HEADER.unpack_from(
        data
    )
    # A 128-cell tile can include the final boundary sample on either axis.
    if (
        magic != b"MLIQ"
        or layout & ~3
        or not 0 < width <= 129 - offset_x
        or not 0 < height <= 129 - offset_y
    ):
        return None
    start = _LIQUID_HEADER.size
    cells = b""
    if not layout & 1:
        cells = data[start + 512 : start + 768]  # Entry IDs precede the 16×16 flag grid.
        start += 768
    size = 0 if layout & 2 else 4 * width * height
    if len(data) != start + size:
        return None
    return _Liquid(offset_x, offset_y, width, height, level, flags, cells, data[start:])


@lru_cache(maxsize=96)
def _tile(path: Path) -> tuple[_Terrain | None, _Liquid | None]:
    try:
        with path.open("rb") as stream:
            header = _MAP_HEADER.unpack(stream.read(_MAP_HEADER.size))
            if header[:2] != (b"MAPS", b"z1.4"):
                return None, None

            def read_section(index, maximum):
                offset, size = header[index : index + 2]
                if offset < _MAP_HEADER.size or not 0 < size <= maximum:
                    return b""
                stream.seek(offset)
                data = stream.read(size)
                return data if len(data) == size else b""

            height = read_section(4, _HEIGHT_HEADER.size + 4 * _HEIGHT_SAMPLES)
            liquid = read_section(6, _LIQUID_HEADER.size + 768 + 4 * 129**2)
            holes = read_section(8, 512)
            return _terrain(height, holes if len(holes) == 512 else b""), _liquid(liquid)
    except (OSError, struct.error):
        return None, None


class TerrainWater:
    def __init__(self, data_dir: str | Path):
        root = Path(data_dir)
        candidates = (
            root / "mangosd/extracted-data/maps",
            root / "extracted-data/maps",
            root / "maps",
        )
        self.maps = next((path for path in candidates if path.is_dir()), candidates[0])

    def _sample(
        self, map_id: int, x: float, y: float, *, shore=False
    ) -> tuple[float | None, float | None]:
        if (grid := _grid(x, y)) is None:
            return None, None
        tile_x, tile_y, row, col = grid
        terrain, liquid = _tile(self.maps / f"{map_id:03}{tile_x:02}{tile_y:02}.map")
        level = liquid.surface(row, col) if liquid else None
        ground = terrain.ground(row, col) if terrain and (shore or level is not None) else None
        if level is not None and ground is not None and level < ground:
            level = None
        return ground, level

    def depth(self, map_id: int, point: Point) -> float | None:
        """Yards below the local liquid surface. Unknown, dry cells and caves return None."""
        x, y, z = point
        ground, level = self._sample(map_id, x, y)
        if level is None or (ground is not None and z < ground - 2):
            return None
        return level - z

    def submerged(self, map_id: int, point: Point) -> bool:
        depth = self.depth(map_id, point)
        return depth is not None and depth >= _DEEP_WATER_YARDS

    def shore_points(self, map_id: int, center: Point, max_yards: float) -> list[Point]:
        """Sample nearby terrain above water before asking the mesh about reachability."""
        points = []
        for radius in (8, 16, 24, 32, 40):
            if radius >= max_yards:
                break
            for direction in range(12):
                angle = direction * math.tau / 12
                x = center[0] + radius * math.cos(angle)
                y = center[1] + radius * math.sin(angle)
                ground, level = self._sample(map_id, x, y, shore=True)
                if ground is None or (level is not None and ground < level):
                    continue
                point = (x, y, ground)
                if math.dist(center, point) <= max_yards:
                    points.append(point)
        return sorted(points, key=lambda point: math.dist(center, point))

    def blocks_route(self, map_id: int, route: Sequence[Point]) -> bool:
        """Block entering deep water. An underwater start can take a short exit."""
        if len(route) < 2:
            return False
        emerged = not self.submerged(map_id, route[0])
        travelled = 0.0
        for start, end in pairwise(route):
            length = math.dist(start[:2], end[:2])
            steps = max(1, math.ceil(length / 2))
            for step in range(1, steps + 1):
                t = step / steps
                point = tuple(a + (b - a) * t for a, b in zip(start, end, strict=True))
                if not self.submerged(map_id, point):
                    emerged = True
                elif emerged or travelled + t * length > _MAX_SUBMERGED_ESCAPE_YARDS:
                    return True
            travelled += length
        return not emerged
