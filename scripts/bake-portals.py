"""Index visual instance-portal doodads in the player's own Vanilla archives.

Only store geometry, with no trigger IDs, destinations or requirements. Scan the
WDT for indoor maps and just the ADTs near client trigger volumes outdoors.
"""

import json
import math
import struct
import sys
from functools import lru_cache
from pathlib import Path

import mpyq

from wowswarm.client.portals import read_area_trigger_catalog

GRID = 1600 / 3
ZERO = 32 * GRID


def chunks(archives, path):
    data = next((data for a in archives if (data := a.read_file(path))), b"")
    result = {}
    offset = 0
    while offset + 8 <= len(data):
        tag, size = struct.unpack_from("<4sI", data, offset)
        offset += 8
        result[tag[::-1]] = data[offset : offset + size]
        offset += size
    return result


def is_portal(path):
    return b"\\instanceportal\\instanceportal" in path.lower() and b"collision" not in path.lower()


def bake(source, data):
    archives = [
        mpyq.MPQArchive(str(source / f"{a}.MPQ"), listfile=False)
        for a in ("patch", "terrain", "wmo")
    ]
    dbc = data / "5875/dbc"
    maps = (dbc / "Map.dbc").read_bytes()
    count, _, size = struct.unpack_from("<III", maps, 4)
    names = {}
    for i in range(count):
        mid, offset = struct.unpack_from("<II", maps, 20 + size * i)
        names[mid] = maps[20 + size * count + offset :].split(b"\0", 1)[0].decode("ascii")
    files = set()
    for trigger in read_area_trigger_catalog(dbc / "AreaTrigger.dbc").values():
        if not (name := names.get(trigger.map_id)):
            continue
        base = f"World\\Maps\\{name}\\{name}"
        files.add((trigger.map_id, base + ".wdt"))
        for dx in (-20, 20):
            for dy in (-20, 20):
                x, y = int(32 - (trigger.y + dy) / GRID), int(32 - (trigger.x + dx) / GRID)
                files.add((trigger.map_id, f"{base}_{x}_{y}.adt"))

    @lru_cache(None)
    def local_markers(wmo):
        m = chunks(archives, wmo)
        markers = []
        for ref, x, y, z, *_ in struct.iter_unpack("<I8fI", m.get(b"MODD", b"")):
            path = m[b"MODN"][ref & 0xFFFFFF :].split(b"\0", 1)[0]
            if is_portal(path):
                markers.append((x, y, z))
        return markers

    markers = set()
    for mid, path in files:
        d = chunks(archives, path)
        # WDT object maps have no ADT origin translation.
        base = 0 if path.endswith(".wdt") else ZERO
        for index, _, y, z, x, *_ in struct.iter_unpack("<II6fHH", d.get(b"MDDF", b"")):
            ref = struct.unpack_from("<I", d[b"MMID"], index * 4)[0]
            if is_portal(d[b"MMDX"][ref:].split(b"\0", 1)[0]):
                markers.add((mid, base - x, base - y, z))
        for index, _, y, z, x, _, yaw, *_ in struct.iter_unpack("<II12f4H", d.get(b"MODF", b"")):
            ref = struct.unpack_from("<I", d[b"MWID"], index * 4)[0] if d.get(b"MWID") else 0
            wmo = d[b"MWMO"][ref:].split(b"\0", 1)[0].decode("ascii")
            a = math.radians(yaw)
            for dx, dy, dz in local_markers(wmo):
                markers.add(
                    (
                        mid,
                        base - x - dx * math.cos(a) + dy * math.sin(a),
                        base - y - dx * math.sin(a) - dy * math.cos(a),
                        z + dz,
                    )
                )
    if not markers:
        raise ValueError("No instance portal art in client archives")
    output = data / "portal-art.json"
    temp = output.with_suffix(".tmp")
    temp.write_text(json.dumps(sorted(markers)))
    temp.replace(output)
    print(f"Indexed {len(markers)} portal placements in {output}")


if __name__ == "__main__":
    bake(Path(sys.argv[1]), Path(sys.argv[2]))
