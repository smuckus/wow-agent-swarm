#!/usr/bin/env python3
"""Prebake client terrain roads into compact road-segment graphs.

    scripts/server roads
    # or:
    uv run --with mpyq --with numpy --with scipy --with scikit-image \
        python scripts/bake-roads.py DATA_DIR OUT_DIR --extracted-dir EXTRACTED_DIR

DATA_DIR holds the copied client MPQ archives (mangosd/client-data/Data).
OUT_DIR and the extracted maps directory must be private storage outside the
repository (REQUIREMENTS.md R24).

The baker reads ADT terrain alpha layers, clips them to the owning area cells
(plus embedded cities), removes liquid and noise, skeletonizes the road masks,
and writes one compressed geometry file per map. Road files contain only
geometry and a tile index; they never contain town names or travel connections.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import struct
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import mpyq
import numpy as np
from scipy import ndimage
from skimage.morphology import skeletonize

from wowswarm.dashboard.areas import GRID_SIZE, AreaLookup
from wowswarm.roads import ROAD_DATA_VERSION

FULL = 1024
HALF = 512
MAP_FOLDERS = {0: "Azeroth", 1: "Kalimdor"}
NEIGHBOURS = [
    (-1, -1),
    (-1, 0),
    (-1, 1),
    (0, -1),
    (0, 1),
    (1, -1),
    (1, 0),
    (1, 1),
]
EMBEDDED_CITY_AREAS = {
    85: {1497},  # Tirisfal Glades -> Undercity
    12: {1519},  # Elwynn Forest -> Stormwind City
    1: {1537},  # Dun Morogh -> Ironforge
    14: {1637},  # Durotar -> Orgrimmar
    215: {1638},  # Mulgore -> Thunder Bluff
    141: {1657},  # Teldrassil -> Darnassus
}


@dataclass(frozen=True)
class ZoneSpec:
    map_id: int
    area_id: int
    name: str
    textures: tuple[str, ...]
    dilate: int = 1
    min_component: int = 0
    min_spur_yards: float = 2.0
    exclude_water: bool = True


# The user-reviewed road texture sets. Zones marked as having no road (or
# explicitly ignored battleground/city maps) intentionally have no entry.
ZONE_ROADS = [
    ZoneSpec(0, 1, "Dun Morogh", ("IronForgeRock06road2.blp", "IronForgeRock09BrownCracks.blp")),
    ZoneSpec(0, 4, "Blasted Lands", ("BlastedLandsRoad.blp",)),
    ZoneSpec(0, 8, "Swamp of Sorrows", ("SwampSorrowsStoneRoad07.blp",)),
    ZoneSpec(
        0,
        10,
        "Duskwood",
        ("DuskwoodCobblestone.blp", "DuskwoodCobblestone2.blp", "KalidarDarnRoad.blp"),
    ),
    ZoneSpec(0, 11, "Wetlands", ("Wetlandsroad01.blp",)),
    ZoneSpec(0, 12, "Elwynn Forest", ("ElwynnCobbleStoneBase.blp",)),
    ZoneSpec(0, 28, "Western Plaguelands", ("TirisFallStoneRoad01.blp", "DuskwoodCobblestone.blp")),
    ZoneSpec(0, 33, "Stranglethorn Vale", ("StrangleThornCobbleStoneRoad.blp",)),
    ZoneSpec(0, 36, "Alterac Mountains", ("AlteracRockRoadBase.blp",)),
    ZoneSpec(0, 38, "Loch Modan", ("LochModanBrickRoadBase.blp",)),
    ZoneSpec(0, 40, "Westfall", ("WestFallCobbleStoneBase.blp",)),
    ZoneSpec(0, 44, "Redridge Mountains", ("RedridgeRockRoadBase.blp",)),
    ZoneSpec(0, 46, "Burning Steppes", ("BurningSteppsSpireRoad01.blp",)),
    ZoneSpec(0, 47, "The Hinterlands", ("AeriePeaksRockRoadBase.blp", "AlteracRockRoadBase.blp")),
    ZoneSpec(0, 85, "Tirisfal Glades", ("TirisFallStoneRoad01.blp",)),
    ZoneSpec(0, 130, "Silverpine Forest", ("SilverPineRoad.blp",)),
    ZoneSpec(
        0, 139, "Eastern Plaguelands", ("EastPlaguedRoadBase.blp", "TirisFallStoneRoad01.blp")
    ),
    ZoneSpec(0, 267, "Hillsbrad Foothills", ("AlteracRockRoadBase.blp",)),
    ZoneSpec(1, 14, "Durotar", ("DurotarRoad.blp",), min_component=6000),
    ZoneSpec(1, 15, "Dustwallow Marsh", ("DuskwallowStoneRoad.blp", "DuskwoodCobblestone.blp")),
    ZoneSpec(1, 16, "Azshara", ("AshzaraRoad.blp",)),
    ZoneSpec(1, 17, "The Barrens", ("BarrensRoad01.blp",)),
    ZoneSpec(1, 141, "Teldrassil", ("KalidarRoad.blp", "KalidarDarnRoad.blp")),
    ZoneSpec(1, 148, "Darkshore", ("DarkshoreRoad.blp",)),
    ZoneSpec(1, 215, "Mulgore", ("MullgoreRoad01.blp",)),
    ZoneSpec(1, 331, "Ashenvale", ("KalidarRoad.blp", "DarkshoreRoad.blp")),
    ZoneSpec(1, 357, "Feralas", ("FeralasRoad.blp",)),
    ZoneSpec(1, 361, "Felwood", ("FelwoodRoad.blp",)),
    ZoneSpec(1, 493, "Moonglade", ("KalidarDarnRoad.blp",)),
    ZoneSpec(1, 618, "Winterspring", ("WinterspringDirt.blp",)),
]


@dataclass
class RawEdge:
    start: int
    end: int
    points: list[tuple[float, float]]


class Archives:
    def __init__(self, data_dir: Path) -> None:
        self.archives = []
        for name in ("patch.MPQ", "terrain.MPQ"):
            path = data_dir / name
            if path.is_file():
                self.archives.append(mpyq.MPQArchive(str(path), listfile=False))
        if not self.archives:
            raise SystemExit(f"No stock MPQ archives in {data_dir}")

    def read(self, name: str) -> bytes | None:
        for archive in self.archives:
            try:
                data = archive.read_file(name)
            except Exception:
                data = None
            if data is not None:
                return data
        return None

    def adt(self, map_id: int, gy: int, gx: int) -> bytes | None:
        folder = MAP_FOLDERS.get(map_id)
        if folder is None:
            return None
        return self.read(f"World\\Maps\\{folder}\\{folder}_{gy:02d}_{gx:02d}.adt")


class LiquidLookup:
    """Reads the extracted VMaNGOS liquid flags for offline road cleanup."""

    def __init__(self, maps_dir: Path) -> None:
        self.maps_dir = maps_dir
        self._cache: dict[tuple[int, int, int], tuple[np.ndarray | None, bool] | None] = {}

    def _load(self, map_id: int, grid_x: int, grid_y: int):
        key = (map_id, grid_x, grid_y)
        if key in self._cache:
            return self._cache[key]
        path = self.maps_dir / f"{map_id:03d}{grid_x:02d}{grid_y:02d}.map"
        try:
            data = path.read_bytes()
            (
                magic,
                version,
                _ao,
                _as,
                _ho,
                _hs,
                liquid_off,
                _liquid_size,
                _holes_off,
                _holes_size,
            ) = struct.unpack_from("<4s4s8I", data, 0)
            if magic != b"MAPS" or version != b"z1.4" or not liquid_off:
                result = None
            else:
                (
                    fourcc,
                    flags,
                    global_flags,
                    _liquid_type,
                    _off_x,
                    _off_y,
                    _width,
                    _height,
                    _level,
                ) = struct.unpack_from("<4sBBHBBBBf", data, liquid_off)
                if fourcc != b"MLIQ":
                    result = None
                elif flags & 0x01:
                    result = (None, bool(global_flags))
                else:
                    pos = liquid_off + 16 + 512
                    cells = (
                        np.frombuffer(data, dtype=np.uint8, count=256, offset=pos).reshape(16, 16)
                        != 0
                    )
                    result = (cells, bool(global_flags))
        except (OSError, struct.error, ValueError):
            result = None
        self._cache[key] = result
        return result

    def tile_mask(self, map_id: int, gy: int, gx: int) -> np.ndarray | None:
        result = self._load(map_id, gx, gy)
        if result is None:
            return None
        cells, global_water = result
        if cells is None:
            return np.ones((FULL, FULL), dtype=bool) if global_water else None
        if not cells.any():
            return None
        return np.repeat(np.repeat(cells, 64, axis=0), 64, axis=1)

    def is_water(self, map_id: int, x: float, y: float) -> bool:
        grid_x = 32.0 - x / GRID_SIZE
        grid_y = 32.0 - y / GRID_SIZE
        if not (0 <= grid_x < 64 and 0 <= grid_y < 64):
            return False
        gx, gy = int(grid_x), int(grid_y)
        result = self._load(map_id, gx, gy)
        if result is None:
            return False
        cells, global_water = result
        if cells is None:
            return global_water
        local_x = min(127, max(0, int((grid_x - gx) * 128)))
        local_y = min(127, max(0, int((grid_y - gy) * 128)))
        return bool(cells[local_x >> 3, local_y >> 3])

    def bridge_fraction(self, map_id: int, a: tuple[float, float], b: tuple[float, float]) -> float:
        samples = 17
        water = 0
        for index in range(1, samples - 1):
            fraction = index / (samples - 1)
            if self.is_water(
                map_id, a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction
            ):
                water += 1
        return water / (samples - 2)


class AreaMasks:
    def __init__(self, lookup: AreaLookup) -> None:
        self.lookup = lookup
        self._flags: dict[tuple[int, frozenset[int]], set[int]] = {}

    def accepted_flags(self, map_id: int, area_ids: set[int]) -> set[int]:
        key = (map_id, frozenset(area_ids))
        if key in self._flags:
            return self._flags[key]
        flags = set()
        for (flag_map, flag), area in self.lookup.by_flag.items():
            if flag_map != map_id:
                continue
            zone = self.lookup.zone_of(area)
            if zone is not None and zone.id in area_ids:
                flags.add(flag)
        self._flags[key] = flags
        return flags

    def tile_mask(self, map_id: int, area_ids: set[int], gy: int, gx: int) -> np.ndarray | None:
        tile = self.lookup.tile(map_id, gx, gy)
        if tile is None:
            return None
        default, cells = tile
        accepted = self.accepted_flags(map_id, area_ids)
        if cells:
            flags = np.asarray(cells, dtype=np.uint16)
            inside = np.isin(flags, list(accepted)).reshape(16, 16)
        else:
            inside = np.full((16, 16), default in accepted, dtype=bool)
        if not inside.any():
            return None
        return np.repeat(np.repeat(inside, 64, axis=0), 64, axis=1)


def iter_chunks(data: bytes):
    pos = 0
    while pos + 8 <= len(data):
        tag = data[pos : pos + 4][::-1]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        yield tag, data[pos + 8 : pos + 8 + size]
        pos += 8 + size


def decode_tile_road_mask(data: bytes, wanted: set[str]) -> np.ndarray:
    mtex: list[str] = []
    for tag, body in iter_chunks(data):
        if tag == b"MTEX":
            mtex = [item.decode("latin1") for item in body.rstrip(b"\0").split(b"\0") if item]
            break
    if not mtex:
        return np.zeros((FULL, FULL), dtype=bool)
    mask = np.zeros((FULL, FULL), dtype=np.uint8)
    for tag, body in iter_chunks(data):
        if tag != b"MCNK":
            continue
        hdr = struct.unpack_from("<16I", body, 0)
        layers = hdr[3]
        ix, iy = hdr[1], hdr[2]
        if not (0 <= ix < 16 and 0 <= iy < 16):
            continue
        layer_base = hdr[7] - 8
        alpha_base = hdr[9] - 8
        for layer_i in range(1, layers):
            texture_i, flags, alpha_offset, _effect = struct.unpack_from(
                "<4I", body, layer_base + 8 + layer_i * 16
            )
            if texture_i >= len(mtex) or flags & 0x200:
                continue
            texture = mtex[texture_i].replace("/", "\\").rsplit("\\", 1)[-1].casefold()
            if texture not in wanted:
                continue
            start = alpha_base + 8 + alpha_offset
            raw = body[start : start + 2048]
            if len(raw) != 2048:
                continue
            values = np.empty(4096, dtype=np.uint8)
            values[0::2] = np.frombuffer(raw, dtype=np.uint8) & 0x0F
            values[1::2] = np.frombuffer(raw, dtype=np.uint8) >> 4
            alpha = values.reshape(64, 64)
            target = mask[iy * 64 : (iy + 1) * 64, ix * 64 : (ix + 1) * 64]
            np.maximum(target, alpha, out=target)
    return mask > 0


def frame_tile_bounds(frame) -> tuple[int, int, int, int]:
    min_gy = max(0, math.floor(32.0 - frame.left / GRID_SIZE))
    max_gy = min(63, math.floor(32.0 - frame.right / GRID_SIZE))
    min_gx = max(0, math.floor(32.0 - frame.top / GRID_SIZE))
    max_gx = min(63, math.floor(32.0 - frame.bottom / GRID_SIZE))
    return min_gy, max_gy, min_gx, max_gx


def pixel_to_world(px: float, py: float, min_gy: int, min_gx: int) -> tuple[float, float]:
    grid_y = min_gy + (px + 0.5) / HALF
    grid_x = min_gx + (py + 0.5) / HALF
    world_y = (32.0 - grid_y) * GRID_SIZE
    world_x = (32.0 - grid_x) * GRID_SIZE
    return float(world_x), float(world_y)


def distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def polyline_length(points: list[tuple[float, float]]) -> float:
    return sum(distance(a, b) for a, b in pairwise(points))


def rdp(points: list[tuple[float, float]], epsilon: float) -> list[tuple[float, float]]:
    if len(points) <= 2:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        if last - first <= 1:
            continue
        ax, ay = points[first]
        bx, by = points[last]
        dx, dy = bx - ax, by - ay
        line_sq = dx * dx + dy * dy
        best_index = -1
        best_distance = epsilon
        for index in range(first + 1, last):
            px, py = points[index]
            if line_sq <= 1e-12:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / line_sq))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best_distance:
                best_distance = d
                best_index = index
        if best_index != -1:
            keep[best_index] = True
            stack.append((first, best_index))
            stack.append((best_index, last))
    return [point for point, kept in zip(points, keep, strict=True) if kept]


def point_at_along(points: list[tuple[float, float]], along: float) -> tuple[float, float]:
    if along <= 0:
        return points[0]
    travelled = 0.0
    for a, b in pairwise(points):
        piece = distance(a, b)
        if travelled + piece >= along:
            if piece <= 1e-12:
                return a
            fraction = (along - travelled) / piece
            return a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction
        travelled += piece
    return points[-1]


def split_polyline(
    points: list[tuple[float, float]], max_yards: float
) -> list[list[tuple[float, float]]]:
    total = polyline_length(points)
    if total <= max_yards + 1e-6:
        return [points]
    cuts = [0.0]
    while cuts[-1] + max_yards < total - 1e-6:
        cuts.append(cuts[-1] + max_yards)
    cuts.append(total)
    cumulative = [0.0]
    for a, b in pairwise(points):
        cumulative.append(cumulative[-1] + distance(a, b))
    pieces = []
    for start, end in pairwise(cuts):
        piece = [point_at_along(points, start)]
        for index, along in enumerate(cumulative):
            if start + 1e-6 < along < end - 1e-6 and distance(piece[-1], points[index]) > 1e-5:
                piece.append(points[index])
        end_point = point_at_along(points, end)
        if distance(piece[-1], end_point) > 1e-5:
            piece.append(end_point)
        pieces.append(piece)
    return pieces


def prune_spurs(
    nodes: list[tuple[float, float]], edges: list[RawEdge], min_yards: float
) -> list[RawEdge]:
    if min_yards <= 0:
        return edges
    edges = list(edges)
    while True:
        degrees = [0] * len(nodes)
        for edge in edges:
            degrees[edge.start] += 1
            degrees[edge.end] += 1
        changed = False
        kept = []
        for edge in edges:
            length = polyline_length(edge.points)
            dead_start = degrees[edge.start] == 1 and degrees[edge.end] >= 2
            dead_end = degrees[edge.end] == 1 and degrees[edge.start] >= 2
            if length < min_yards and (dead_start or dead_end):
                changed = True
                continue
            kept.append(edge)
        edges = kept
        if not changed:
            return edges


def skeleton_graph(
    skeleton: np.ndarray,
    min_gy: int,
    min_gx: int,
    *,
    min_spur_yards: float,
    max_segment_yards: float,
) -> tuple[list[tuple[float, float]], list[RawEdge]]:
    height, width = skeleton.shape
    padded = np.pad(skeleton.astype(np.uint8), 1)
    degree = np.zeros((height, width), dtype=np.uint8)
    for dy, dx in NEIGHBOURS:
        degree += padded[1 + dy : 1 + dy + height, 1 + dx : 1 + dx + width]
    degree *= skeleton

    special = skeleton & (degree != 2)
    labels, node_count = ndimage.label(special, structure=np.ones((3, 3), dtype=np.uint8))
    nodes: list[tuple[float, float]] = []
    if node_count:
        special_pixels = np.argwhere(special)
        special_labels = labels[special]
        sums = np.zeros((node_count + 1, 2), dtype=np.float64)
        np.add.at(sums, special_labels, special_pixels)
        counts = np.bincount(special_labels, minlength=node_count + 1)
        for node_index in range(1, node_count + 1):
            mean_y, mean_x = sums[node_index] / max(1, counts[node_index])
            nodes.append(pixel_to_world(mean_x, mean_y, min_gy, min_gx))

    special_to_node = np.full((height, width), -1, dtype=np.int32)
    if node_count:
        special_to_node[special] = labels[special] - 1

    ports: dict[tuple[int, int], set[int]] = defaultdict(set)
    if node_count:
        for y, x in np.argwhere(special):
            node = int(special_to_node[y, x])
            for dy, dx in NEIGHBOURS:
                ny, nx = int(y) + dy, int(x) + dx
                if (
                    0 <= ny < height
                    and 0 <= nx < width
                    and skeleton[ny, nx]
                    and special_to_node[ny, nx] == -1
                ):
                    ports[(ny, nx)].add(node)

    visited = np.zeros((height, width), dtype=bool)
    raw_edges: list[RawEdge] = []

    def add_chain(start_node: int, end_node: int, chain: list[tuple[int, int]]) -> None:
        if not chain and start_node == end_node:
            return
        points = [nodes[start_node]]
        for y, x in chain:
            points.append(pixel_to_world(float(x), float(y), min_gy, min_gx))
        points.append(nodes[end_node])
        simplified = rdp(points, 0.75)
        if polyline_length(simplified) > 0.05:
            raw_edges.append(RawEdge(start_node, end_node, simplified))

    for (py, px), node_set in ports.items():
        if visited[py, px]:
            continue
        nodes_list = sorted(node_set)
        if len(nodes_list) > 1:
            visited[py, px] = True
            for first, second in pairwise(nodes_list):
                add_chain(first, second, [(py, px)])
            continue
        start_node = nodes_list[0]
        prev: tuple[int, int] | None = None
        for dy, dx in NEIGHBOURS:
            ny, nx = py + dy, px + dx
            if 0 <= ny < height and 0 <= nx < width and special_to_node[ny, nx] == start_node:
                prev = (ny, nx)
                break
        visited[py, px] = True
        chain = [(py, px)]
        cur = (py, px)
        end_node: int | None = None
        while True:
            y, x = cur
            next_pixel = None
            for dy, dx in NEIGHBOURS:
                ny, nx = y + dy, x + dx
                if not (0 <= ny < height and 0 <= nx < width) or not skeleton[ny, nx]:
                    continue
                if (ny, nx) == prev:
                    continue
                node = int(special_to_node[ny, nx])
                if node != -1:
                    end_node = node
                    break
                if visited[ny, nx]:
                    continue
                next_pixel = (ny, nx)
                break
            if end_node is not None or next_pixel is None:
                break
            visited[next_pixel] = True
            chain.append(next_pixel)
            prev, cur = cur, next_pixel
        if end_node is not None:
            add_chain(start_node, end_node, chain)

    # Any unvisited non-special skeleton is a closed loop with no junction.
    remaining = np.argwhere(skeleton & ~special & ~visited)
    for y, x in remaining:
        if visited[y, x]:
            continue
        loop_node = len(nodes)
        start = (int(y), int(x))
        nodes.append(pixel_to_world(float(x), float(y), min_gy, min_gx))
        neighbors = []
        for dy, dx in NEIGHBOURS:
            ny, nx = start[0] + dy, start[1] + dx
            if (
                0 <= ny < height
                and 0 <= nx < width
                and skeleton[ny, nx]
                and special_to_node[ny, nx] == -1
            ):
                neighbors.append((ny, nx))
        if not neighbors:
            visited[start] = True
            continue
        visited[start] = True
        chain = [start]
        prev, cur = start, neighbors[0]
        while cur != start and not visited[cur]:
            visited[cur] = True
            chain.append(cur)
            next_pixel = None
            for dy, dx in NEIGHBOURS:
                ny, nx = cur[0] + dy, cur[1] + dx
                if not (0 <= ny < height and 0 <= nx < width) or not skeleton[ny, nx]:
                    continue
                candidate = (ny, nx)
                if candidate == prev or visited[candidate] or special_to_node[ny, nx] != -1:
                    continue
                next_pixel = candidate
                break
            if next_pixel is None:
                break
            prev, cur = cur, next_pixel
        add_chain(loop_node, loop_node, chain)

    raw_edges = prune_spurs(nodes, raw_edges, min_spur_yards)

    # Split long centerline chains into compact segments for fast local queries.
    split_edges: list[RawEdge] = []
    for edge in raw_edges:
        pieces = split_polyline(edge.points, max_segment_yards)
        if not pieces:
            continue
        previous_node = edge.start
        for index, piece in enumerate(pieces):
            if index == len(pieces) - 1:
                end_node = edge.end
            else:
                end_node = len(nodes)
                nodes.append(piece[-1])
            split_edges.append(RawEdge(previous_node, end_node, piece))
            previous_node = end_node

    # Keep only nodes referenced by an edge.
    used = sorted({edge.start for edge in split_edges} | {edge.end for edge in split_edges})
    remap = {old: new for new, old in enumerate(used)}
    compact_nodes = [nodes[index] for index in used]
    compact_edges = [
        RawEdge(remap[edge.start], remap[edge.end], edge.points) for edge in split_edges
    ]
    return compact_nodes, compact_edges


def build_zone_graph(
    spec: ZoneSpec,
    lookup: AreaLookup,
    area_masks: AreaMasks,
    liquid: LiquidLookup,
    archives: Archives,
    *,
    max_segment_yards: float,
) -> tuple[list[tuple[float, float]], list[RawEdge]]:
    frame = lookup.frames.get((spec.map_id, spec.area_id))
    if frame is None:
        raise ValueError(f"no WorldMapArea frame for {spec.name}")
    min_gy, max_gy, min_gx, max_gx = frame_tile_bounds(frame)
    accepted = {spec.area_id, *EMBEDDED_CITY_AREAS.get(spec.area_id, set())}
    wanted = {texture.casefold() for texture in spec.textures}
    tiles: dict[tuple[int, int], np.ndarray] = {}

    for gy in range(min_gy, max_gy + 1):
        for gx in range(min_gx, max_gx + 1):
            adt = archives.adt(spec.map_id, gy, gx)
            if adt is None:
                continue
            mask = decode_tile_road_mask(adt, wanted)
            if not mask.any():
                continue
            inside = area_masks.tile_mask(spec.map_id, accepted, gy, gx)
            if inside is None:
                continue
            mask &= inside
            if spec.exclude_water:
                water = liquid.tile_mask(spec.map_id, gy, gx)
                if water is not None:
                    mask &= ~water
            if not mask.any():
                continue
            half = mask.reshape(HALF, 2, HALF, 2).any(axis=(1, 3))
            tiles[(gy, gx)] = half

    if not tiles:
        return [], []
    used_gy = [gy for gy, _gx in tiles]
    used_gx = [gx for _gy, gx in tiles]
    min_used_gy, max_used_gy = min(used_gy), max(used_gy)
    min_used_gx, max_used_gx = min(used_gx), max(used_gx)
    mosaic = np.zeros(
        ((max_used_gx - min_used_gx + 1) * HALF, (max_used_gy - min_used_gy + 1) * HALF),
        dtype=bool,
    )
    for (gy, gx), tile in tiles.items():
        y0 = (gx - min_used_gx) * HALF
        x0 = (gy - min_used_gy) * HALF
        mosaic[y0 : y0 + HALF, x0 : x0 + HALF] = tile

    work = mosaic
    if spec.dilate:
        work = ndimage.binary_dilation(
            work, structure=np.ones((3, 3), dtype=bool), iterations=spec.dilate
        )
    if spec.min_component > 0:
        labels, _count = ndimage.label(work, structure=np.ones((3, 3), dtype=bool))
        sizes = np.bincount(labels.ravel())
        keep = sizes >= spec.min_component
        keep[0] = False
        work = keep[labels]
    if not work.any():
        return [], []

    skeleton = skeletonize(work)
    nodes, edges = skeleton_graph(
        skeleton,
        min_used_gy,
        min_used_gx,
        min_spur_yards=spec.min_spur_yards,
        max_segment_yards=max_segment_yards,
    )
    print(
        f"  {spec.map_id}-{spec.area_id} {spec.name}: "
        f"tiles={len(tiles)} road_px={int(work.sum())} skeleton_px={int(skeleton.sum())} "
        f"nodes={len(nodes)} segments={len(edges)}"
    )
    return nodes, edges


def merge_map_graphs(
    map_id: int,
    zone_graphs: list[tuple[ZoneSpec, list[tuple[float, float]], list[RawEdge]]],
    liquid: LiquidLookup,
    *,
    max_segment_yards: float,
    small_gap_yards: float = 140.0,
    bridge_gap_yards: float = 260.0,
) -> tuple[list[tuple[float, float]], list[RawEdge]]:
    nodes: list[tuple[float, float]] = []
    edges: list[RawEdge] = []
    for _spec, zone_nodes, zone_edges in zone_graphs:
        offset = len(nodes)
        nodes.extend(zone_nodes)
        for edge in zone_edges:
            edges.append(RawEdge(edge.start + offset, edge.end + offset, edge.points))

    parent = list(range(len(nodes)))

    def find(node_id: int) -> int:
        while parent[node_id] != node_id:
            parent[node_id] = parent[parent[node_id]]
            node_id = parent[node_id]
        return node_id

    def union(first: int, second: int) -> None:
        first_root = find(first)
        second_root = find(second)
        if first_root != second_root:
            parent[second_root] = first_root

    for edge in edges:
        union(edge.start, edge.end)
    raw_component = [find(node_id) for node_id in range(len(nodes))]

    # Find true dead ends and their outward tangents.
    incident: dict[int, list[int]] = defaultdict(list)
    for edge_index, edge in enumerate(edges):
        incident[edge.start].append(edge_index)
        incident[edge.end].append(edge_index)
    endpoints: dict[int, tuple[float, float, float, float]] = {}
    for node_id, edge_ids in incident.items():
        if len(edge_ids) != 1:
            continue
        edge = edges[edge_ids[0]]
        points = edge.points
        if len(points) < 2:
            continue
        if edge.start == node_id:
            ax, ay = points[1]
            bx, by = points[0]
        elif edge.end == node_id:
            ax, ay = points[-2]
            bx, by = points[-1]
        else:
            continue
        dx, dy = bx - ax, by - ay
        length = math.hypot(dx, dy)
        if length <= 1e-9:
            continue
        endpoints[node_id] = (bx, by, dx / length, dy / length)

    # Spatial buckets keep endpoint pairing cheap.
    bucket_size = 64.0
    buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
    for node_id, (x, y, _ox, _oy) in endpoints.items():
        buckets[(math.floor(x / bucket_size), math.floor(y / bucket_size))].append(node_id)

    candidates: list[tuple[float, int, int]] = []
    seen_pairs: set[tuple[int, int]] = set()
    for node_id, (ax, ay, aoutx, aouty) in endpoints.items():
        bx0 = math.floor(ax / bucket_size)
        by0 = math.floor(ay / bucket_size)
        reach = math.ceil(bridge_gap_yards / bucket_size)
        for bx in range(bx0 - reach, bx0 + reach + 1):
            for by in range(by0 - reach, by0 + reach + 1):
                for other_id in buckets.get((bx, by), ()):
                    if other_id <= node_id:
                        continue
                    pair = (node_id, other_id)
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    ox, oy, ooutx, oouty = endpoints[other_id]
                    dx, dy = ox - ax, oy - ay
                    gap = math.hypot(dx, dy)
                    if gap <= 0.01 or gap > bridge_gap_yards:
                        continue
                    ux, uy = dx / gap, dy / gap
                    align_a = aoutx * ux + aouty * uy
                    align_b = -(ooutx * ux + oouty * uy)
                    if gap <= 15.0:
                        # Skeleton endpoints a few yards apart are breaks in a
                        # single road, even when a bend makes their tangents
                        # point away from one another.
                        pass
                    elif gap <= small_gap_yards:
                        if align_a < 0.20 or align_b < 0.20:
                            continue
                    else:
                        if align_a < 0.55 or align_b < 0.55:
                            continue
                        if liquid.bridge_fraction(map_id, (ax, ay), (ox, oy)) < 0.30:
                            continue
                    candidates.append((gap, node_id, other_id))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    used_endpoints: set[int] = set()
    connectors = 0
    for _gap, first, second in candidates:
        if first in used_endpoints or second in used_endpoints:
            continue
        if raw_component[first] == raw_component[second]:
            # Two dead ends of an already connected road may be close together,
            # especially on a short fragment or bend. Adding another edge would
            # only duplicate the fragment while consuming endpoints needed
            # elsewhere. Separate fragments may still add legitimate shortcuts.
            continue
        used_endpoints.add(first)
        used_endpoints.add(second)
        points = [nodes[first], nodes[second]]
        pieces = split_polyline(points, max_segment_yards)
        previous_node = first
        for index, piece in enumerate(pieces):
            if index == len(pieces) - 1:
                end_node = second
            else:
                end_node = len(nodes)
                nodes.append(piece[-1])
            edges.append(RawEdge(previous_node, end_node, piece))
            previous_node = end_node
        connectors += 1
    if connectors:
        print(f"  connected {connectors} road-end gaps")

    used = sorted({edge.start for edge in edges} | {edge.end for edge in edges})
    remap = {old: new for new, old in enumerate(used)}
    compact_nodes = [nodes[index] for index in used]
    compact_edges = [RawEdge(remap[edge.start], remap[edge.end], edge.points) for edge in edges]
    return compact_nodes, compact_edges


def write_map_road(
    map_id: int,
    nodes: list[tuple[float, float]],
    edges: list[RawEdge],
    out_dir: Path,
) -> tuple[int, int]:
    rounded_nodes = [(round(x, 2), round(y, 2)) for x, y in nodes]
    segments = []
    tiles: dict[str, list[int]] = defaultdict(list)
    for segment_id, edge in enumerate(edges):
        points = [(round(x, 2), round(y, 2)) for x, y in edge.points]
        points[0] = rounded_nodes[edge.start]
        points[-1] = rounded_nodes[edge.end]
        cleaned = [points[0]]
        for point in points[1:]:
            if distance(cleaned[-1], point) > 0.01:
                cleaned.append(point)
        if len(cleaned) < 2:
            cleaned = [points[0], points[-1]]
        length = polyline_length(cleaned)
        segments.append(
            {
                "id": segment_id,
                "start": edge.start,
                "end": edge.end,
                "length": round(length, 2),
                "points": [[x, y] for x, y in cleaned],
            }
        )
        xs = [point[0] for point in cleaned]
        ys = [point[1] for point in cleaned]
        gy_low = max(0, math.floor(32.0 - max(ys) / GRID_SIZE))
        gy_high = min(63, math.floor(32.0 - min(ys) / GRID_SIZE))
        gx_low = max(0, math.floor(32.0 - max(xs) / GRID_SIZE))
        gx_high = min(63, math.floor(32.0 - min(xs) / GRID_SIZE))
        for gy in range(gy_low, gy_high + 1):
            for gx in range(gx_low, gx_high + 1):
                tiles[f"{gy:02d}_{gx:02d}"].append(segment_id)

    payload = {
        "version": ROAD_DATA_VERSION,
        "map": map_id,
        "nodes": [{"id": index, "x": x, "y": y} for index, (x, y) in enumerate(rounded_nodes)],
        "segments": segments,
        "tiles": {key: sorted(set(values)) for key, values in sorted(tiles.items())},
    }
    target = out_dir / f"{map_id:03d}.roads.json.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(target, "wt", encoding="utf-8", compresslevel=9) as file:
        json.dump(payload, file, separators=(",", ":"))
    return len(rounded_nodes), len(segments)


def parse_args() -> argparse.Namespace:
    default_root = os.environ.get("WOWSWARM_DATA_DIR")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "data_dir",
        nargs="?",
        default=str(Path(default_root) / "mangosd/client-data/Data") if default_root else None,
        help="directory containing the copied stock MPQ archives",
    )
    parser.add_argument(
        "out_dir",
        nargs="?",
        default=None,
        help="output directory for prebaked road files",
    )
    parser.add_argument(
        "--extracted-dir",
        default=str(Path(default_root) / "mangosd/extracted-data") if default_root else None,
        help="directory containing maps/ and 5875/dbc/",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        help="bake only the named zone (name or map-area), repeatable; comma separated accepted",
    )
    parser.add_argument("--max-segment-yards", type=float, default=25.0)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.data_dir or not args.extracted_dir:
        raise SystemExit("pass DATA_DIR and --extracted-dir, or set WOWSWARM_DATA_DIR")
    data_dir = Path(args.data_dir)
    extracted_dir = Path(args.extracted_dir)
    out_dir = Path(args.out_dir) if args.out_dir else extracted_dir / "roads"
    only: set[str] = set()
    for item in args.only:
        for part in item.split(","):
            if part.strip():
                only.add(part.strip().casefold())
    specs = [
        spec
        for spec in ZONE_ROADS
        if not only or spec.name.casefold() in only or f"{spec.map_id}-{spec.area_id}" in only
    ]
    if not specs:
        raise SystemExit("no zones matched --only")

    lookup = AreaLookup(extracted_dir)
    area_masks = AreaMasks(lookup)
    liquid = LiquidLookup(extracted_dir / "maps")
    archives = Archives(data_dir)
    by_map: dict[int, list[tuple[ZoneSpec, list[tuple[float, float]], list[RawEdge]]]] = (
        defaultdict(list)
    )
    for spec in specs:
        print(f"baking {spec.map_id}-{spec.area_id} {spec.name}")
        zone_nodes, zone_edges = build_zone_graph(
            spec,
            lookup,
            area_masks,
            liquid,
            archives,
            max_segment_yards=args.max_segment_yards,
        )
        by_map[spec.map_id].append((spec, zone_nodes, zone_edges))

    for map_id, zone_graphs in sorted(by_map.items()):
        nodes, edges = merge_map_graphs(
            map_id,
            zone_graphs,
            liquid,
            max_segment_yards=args.max_segment_yards,
        )
        node_count, segment_count = write_map_road(map_id, nodes, edges, out_dir)
        target = out_dir / f"{map_id:03d}.roads.json.gz"
        print(f"wrote {target}: {node_count} nodes, {segment_count} segments")


if __name__ == "__main__":
    main()
