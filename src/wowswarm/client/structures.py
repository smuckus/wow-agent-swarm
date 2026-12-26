"""Static world geometry from the client's extracted collision tiles.

Keep names, bounds and placement IDs private. A placement is neither an
entrance nor evidence about the contents of a building.
"""

import math
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_TILE = 1600 / 3
_MID = 32 * _TILE
_PLACEMENT = struct.Struct("<IHI13fI")


@dataclass(frozen=True)
class Structure:
    shape: str
    origin: tuple
    lower: tuple
    upper: tuple

    def contains(self, point):
        return all(a <= x <= b for a, x, b in zip(self.lower, point, self.upper, strict=True))


def _shape(name):
    # Coarse visual classes only. Many WMOs are bridges, walls or other scenery.
    if any(key in name for key in (b"cave", b"mine", b"tunnel", b"den.", b"cavern", b"crypt")):
        return "cave or tunnel"
    if any(
        key in name
        for key in (
            b"house",
            b"hut",
            b"inn.",
            b"hall",
            b"shop",
            b"tower",
            b"barracks",
            b"barn",
            b"abbey",
            b"mill",
            b"chapel",
            b"forge",
        )
    ):
        return "building"
    return "structure"


def placements(data):
    if data[:8] != b"VMAP_7.0" or len(data) < 12:
        return
    offset = 12
    for _ in range(struct.unpack_from("<I", data, 8)[0]):
        if offset + _PLACEMENT.size > len(data):
            return
        flags, _, _, x, y, z, _, _, _, _, x0, y0, z0, x1, y1, z1, size = _PLACEMENT.unpack_from(
            data, offset
        )
        offset += _PLACEMENT.size
        if flags not in (4, 5) or size > 500 or offset + size + 4 > len(data):
            return
        name = data[offset : offset + size].lower()
        offset += size + 4  # spatial index
        if flags == 4 and name.endswith(b".wmo"):
            yield Structure(
                _shape(name),
                (_MID - x, _MID - y, z),
                (_MID - x1, _MID - y1, z0),
                (_MID - x0, _MID - y0, z1),
            )


@lru_cache(maxsize=64)
def _tile(root, map_id, x, y):
    filename = f"{map_id:03}_{y:02}_{x:02}.vmtile"
    for path in ("mangosd/extracted-data/vmaps", "extracted-data/vmaps", "vmaps"):
        try:
            return tuple(placements((Path(root) / path / filename).read_bytes()))
        except OSError:
            continue
    return ()


def nearby(root, map_id, point, radius):
    if not root:
        return ()

    def indices(value):
        return range(
            math.floor(32 - (value + radius) / _TILE), math.floor(32 - (value - radius) / _TILE) + 1
        )

    return tuple(
        dict.fromkeys(
            row
            for x in indices(point[0])
            for y in indices(point[1])
            for row in _tile(root, map_id, x, y)
            if row.contains(point) or math.dist(row.origin, point) <= radius
        )
    )


def sky_rays(eye):
    x, y, z = eye
    return [(x + dx, y + dy, z + 30) for dx, dy in ((0, 0), (6, 0), (-6, 0), (0, 6), (0, -6))]


def cover(clear):
    if not clear[0] and sum(clear) <= 1:
        return "covered"
    return "open" if clear[0] and sum(clear) >= 4 else "partial"
