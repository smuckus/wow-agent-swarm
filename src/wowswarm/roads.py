"""Prebaked client road geometry and local road queries.

The road graph is built offline from the client's terrain alpha layers and
stored under private game data. Runtime code only reads that compact file, so
the headless client never opens terrain MPQs or runs image filtering while
playing.

Road files contain geometry only: nodes, polylines and a tile index. They do
not contain town names, destination names or travel connections.
"""

from __future__ import annotations

import gzip
import heapq
import json
import math
import os
import struct
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

ROAD_DATA_VERSION = 1
GRID_SIZE = struct.unpack("<f", struct.pack("<f", 533.33333))[0]
DEFAULT_ROAD_VIEW_RADIUS = 50.0
DEFAULT_ON_ROAD_DISTANCE = 4.0
DEFAULT_ROAD_SNAP = 12.0
DEFAULT_ROAD_ROUTE_START_SNAP = 220.0
DEFAULT_ROAD_ROUTE_GOAL_SNAP = 120.0
DEFAULT_ROAD_JUNCTION_TURN = math.radians(60.0)
ROAD_JUNCTION_ARRIVAL_RADIUS = 1.0
ROAD_CONTINUATION_RADIUS = DEFAULT_ON_ROAD_DISTANCE
ROAD_BRANCH_LOOKAHEAD = 24.0


@dataclass(frozen=True, slots=True)
class RoadContinuation:
    """Direction and prior segments at the end of a bounded road leg."""

    map_id: int
    heading: float
    segment: int
    toward_end: bool
    point: tuple[float, float]
    visited: frozenset[int]

    def near(self, map_id: int, x: float, y: float) -> bool:
        return self.map_id == map_id and math.dist(self.point, (x, y)) <= ROAD_CONTINUATION_RADIUS


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _angle_difference(a: float, b: float) -> float:
    d = abs(a - b) % (2 * math.pi)
    return min(d, 2 * math.pi - d)


def _bearing(ax: float, ay: float, bx: float, by: float) -> float:
    return math.atan2(by - ay, bx - ax) % (2 * math.pi)


def _tile_for_point(x: float, y: float) -> str | None:
    grid_y = 32.0 - y / GRID_SIZE
    grid_x = 32.0 - x / GRID_SIZE
    if not (0.0 <= grid_y < 64.0 and 0.0 <= grid_x < 64.0):
        return None
    return f"{int(grid_y):02d}_{int(grid_x):02d}"


def _tiles_in_radius(x: float, y: float, radius: float) -> list[str]:
    gy_min = max(0, math.floor(32.0 - (y + radius) / GRID_SIZE))
    gy_max = min(63, math.floor(32.0 - (y - radius) / GRID_SIZE))
    gx_min = max(0, math.floor(32.0 - (x + radius) / GRID_SIZE))
    gx_max = min(63, math.floor(32.0 - (x - radius) / GRID_SIZE))
    if gy_min > gy_max or gx_min > gx_max:
        return []
    return [
        f"{gy:02d}_{gx:02d}" for gy in range(gy_min, gy_max + 1) for gx in range(gx_min, gx_max + 1)
    ]


def _roads_dir(data_dir: str | Path | None) -> Path | None:
    root_text = (
        os.path.expanduser(os.fspath(data_dir))
        if data_dir
        else (os.environ.get("WOWSWARM_DATA_DIR") or os.environ.get("WOWSWARM_DASHBOARD_DATA_DIR"))
    )
    if not root_text:
        return None
    root = Path(root_text)
    if root.is_dir() and any(root.glob("*.roads.json*")):
        return root
    for relative in (
        Path("mangosd/extracted-data/roads"),
        Path("extracted-data/roads"),
        Path("roads"),
    ):
        candidate = root / relative
        if candidate.is_dir():
            return candidate
    return root / "mangosd/extracted-data/roads"


def _segment_projection(
    points: tuple[tuple[float, float], ...], x: float, y: float
) -> tuple[float, float, float, int, float, float, float]:
    """Return distance, projected point, piece index, t, arc distance, piece length."""
    best: tuple[float, float, float, int, float, float, float] | None = None
    travelled = 0.0
    for index, ((ax, ay), (bx, by)) in enumerate(pairwise(points)):
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        length = math.sqrt(length_sq)
        t = (
            0.0
            if length_sq <= 1e-12
            else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length_sq))
        )
        px, py = ax + dx * t, ay + dy * t
        distance = math.hypot(x - px, y - py)
        if best is None or distance < best[0]:
            best = (distance, px, py, index, t, travelled + length * t, length)
        travelled += length
    if best is None:
        ax, ay = points[0]
        return math.hypot(x - ax, y - ay), ax, ay, 0, 0.0, 0.0, 0.0
    return best


def road_progress(points: list[list[float]], x: float, y: float) -> float:
    """Measure the actual position along the requested road, excluding the road snap."""
    if not points:
        return 0.0
    distance, _, _, _, _, along, _ = _segment_projection(tuple(map(tuple, points)), x, y)
    return along if distance <= DEFAULT_ON_ROAD_DISTANCE else 0.0


def _trim_polyline(
    points: list[tuple[float, float]], max_yards: float
) -> tuple[list[tuple[float, float]], float]:
    if not points:
        return [], 0.0
    result = [points[0]]
    travelled = 0.0
    for a, b in pairwise(points):
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        if length <= 0:
            continue
        if travelled + length >= max_yards:
            fraction = max(0.0, min(1.0, (max_yards - travelled) / length))
            result.append((a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction))
            return result, max_yards
        result.append(b)
        travelled += length
    return result, travelled


@dataclass(frozen=True)
class RoadNode:
    id: int
    x: float
    y: float
    degree: int
    segments: tuple[int, ...]


@dataclass(frozen=True)
class RoadSegment:
    id: int
    start: int
    end: int
    points: tuple[tuple[float, float], ...]
    length: float


class RoadMap:
    """One map's prebaked road graph."""

    def __init__(self, map_id: int, data: dict) -> None:
        if data.get("version") != ROAD_DATA_VERSION:
            raise ValueError("unsupported road data version")
        if data.get("map") != map_id:
            raise ValueError("road data map mismatch")
        raw_nodes = data.get("nodes")
        raw_segments = data.get("segments")
        raw_tiles = data.get("tiles")
        if (
            not isinstance(raw_nodes, list)
            or not isinstance(raw_segments, list)
            or not isinstance(raw_tiles, dict)
        ):
            raise ValueError("malformed road data")

        segments = []
        node_segments: dict[int, list[int]] = {}
        for raw in raw_segments:
            points = tuple((float(p[0]), float(p[1])) for p in raw.get("points", []))
            if len(points) < 2:
                continue
            segment = RoadSegment(
                id=int(raw["id"]),
                start=int(raw["start"]),
                end=int(raw["end"]),
                points=points,
                length=float(raw.get("length") or 0.0),
            )
            segments.append(segment)
            node_segments.setdefault(segment.start, []).append(segment.id)
            node_segments.setdefault(segment.end, []).append(segment.id)
        self.map_id = map_id
        self._source_ranges: dict[int, tuple[tuple[int, float, float], ...]] = {}
        self.segments = tuple(segments)
        self.segments_by_id = {segment.id: segment for segment in self.segments}
        self.nodes: dict[int, RoadNode] = {}
        for raw in raw_nodes:
            node_id = int(raw["id"])
            incident = tuple(sorted(node_segments.get(node_id, ())))
            self.nodes[node_id] = RoadNode(
                id=node_id,
                x=float(raw["x"]),
                y=float(raw["y"]),
                degree=len(incident),
                segments=incident,
            )
        self.node_adjacency: dict[int, list[tuple[int, int]]] = {}
        for segment in self.segments:
            self.node_adjacency.setdefault(segment.start, []).append((segment.end, segment.id))
            self.node_adjacency.setdefault(segment.end, []).append((segment.start, segment.id))
        self.node_tiles: dict[str, list[int]] = {}
        for node in self.nodes.values():
            tile = _tile_for_point(node.x, node.y)
            if tile is not None:
                self.node_tiles.setdefault(tile, []).append(node.id)
        self.tiles = {
            str(key): tuple(int(value) for value in values)
            for key, values in raw_tiles.items()
            if isinstance(values, list)
        }

    def compact(self) -> tuple[RoadMap, dict[int, int]]:
        """Contract degree-two chains without changing junctions or polyline geometry."""
        edges = []
        aliases = {}
        source_ranges = {}
        next_id = max(self.segments_by_id, default=-1) + 1
        for origin in self.nodes.values():
            if origin.degree == 2:
                continue
            for first in origin.segments:
                if first in aliases:
                    continue
                chain = []
                points = []
                node = origin
                segment_id = first
                while segment_id not in aliases and segment_id not in chain:
                    segment = self.segments_by_id[segment_id]
                    part = self._oriented_segment_points(segment, node.id)
                    if points and points[-1] != part[0]:
                        break
                    points.extend(part[1:] if points else part)
                    chain.append(segment_id)
                    node = self.nodes[segment.end if segment.start == node.id else segment.start]
                    if node.degree != 2:
                        break
                    segment_id = next(sid for sid in node.segments if sid != segment_id)

                # Keep closed rings and chains with mismatched endpoint geometry intact.
                if len(chain) < 2 or node.id == origin.id or node.degree == 2:
                    continue
                edges.append(
                    RoadSegment(
                        next_id,
                        origin.id,
                        node.id,
                        tuple(points),
                        math.fsum(self.segments_by_id[sid].length for sid in chain),
                    )
                )
                aliases.update(dict.fromkeys(chain, next_id))
                ranges = []
                offset = 0.0
                for sid in chain:
                    end = offset + math.fsum(
                        math.dist(a, b) for a, b in pairwise(self.segments_by_id[sid].points)
                    )
                    ranges.append((sid, offset, end))
                    offset = end
                source_ranges[next_id] = tuple(ranges)
                next_id += 1

        edges.extend(segment for segment in self.segments if segment.id not in aliases)
        if not aliases:
            return self, {}
        endpoints = {node for segment in edges for node in (segment.start, segment.end)}
        graph = RoadMap(
            self.map_id,
            {
                "version": ROAD_DATA_VERSION,
                "map": self.map_id,
                "nodes": [
                    {"id": node.id, "x": node.x, "y": node.y}
                    for node in self.nodes.values()
                    if node.id in endpoints
                ],
                "segments": [
                    {
                        "id": row.id,
                        "start": row.start,
                        "end": row.end,
                        "points": row.points,
                        "length": row.length,
                    }
                    for row in edges
                ],
                "tiles": {
                    key: sorted({aliases.get(segment, segment) for segment in values})
                    for key, values in self.tiles.items()
                },
            },
        )
        graph._source_ranges = source_ranges
        return graph, aliases

    def _source_segments_along(self, segment, projection, toward_end, distance):
        ranges = self._source_ranges.get(segment.id)
        if not ranges:
            return [segment.id]
        _, _, _, _, _, start, _ = _segment_projection(
            segment.points, projection["x"], projection["y"]
        )
        if distance <= 1e-5:
            return [next((sid for sid, _, end in ranges if start < end - 1e-5), ranges[-1][0])]
        if toward_end:
            return [
                sid
                for sid, low, high in ranges
                if high > start + 1e-5 and low < start + distance - 1e-5
            ]
        return [
            sid
            for sid, low, high in reversed(ranges)
            if low < start - 1e-5 and high > start - distance + 1e-5
        ]

    def _candidate_segments(self, x: float, y: float, radius: float) -> set[int]:
        ids: set[int] = set()
        for key in _tiles_in_radius(x, y, radius):
            ids.update(self.tiles.get(key, ()))
        return ids

    def terminal_chain(self, node_id: int) -> tuple[RoadNode, list[int]]:
        """Walk from a dead-end node to its first junction or opposite dead end."""
        node = self.nodes[node_id]
        previous = None
        segments = []
        while node.degree <= 2:
            segment_id = next((sid for sid in node.segments if sid != previous), None)
            if segment_id is None or segment_id in segments:
                break
            segments.append(segment_id)
            segment = self.segments_by_id[segment_id]
            node = self.nodes[segment.end if segment.start == node.id else segment.start]
            previous = segment_id
        return node, segments

    def short_terminal_branches(self, cutoff: float):
        """Find branches below the cutoff against this unchanged graph."""
        for node in self.nodes.values():
            if node.degree != 1:
                continue
            junction, chain = self.terminal_chain(node.id)
            if junction.degree < 3:
                continue
            length = math.fsum(
                math.dist(a, b)
                for sid in chain
                for a, b in pairwise(self.segments_by_id[sid].points)
            )
            if length < cutoff:
                yield node, junction, chain, length

    def nearest_segments(self, x: float, y: float, radius: float) -> list[dict]:
        found = []
        for segment_id in self._candidate_segments(x, y, radius):
            segment = self.segments_by_id.get(segment_id)
            if segment is None:
                continue
            distance, px, py, index, t, along, piece_length = _segment_projection(
                segment.points, x, y
            )
            if distance > radius:
                continue
            if piece_length > 0:
                bx, by = segment.points[index + 1]
                ax, ay = segment.points[index]
                forward_bearing = _bearing(ax, ay, bx, by)
            else:
                forward_bearing = 0.0
            found.append(
                {
                    "segment": segment,
                    "distance": distance,
                    "x": px,
                    "y": py,
                    "piece": index,
                    "t": t,
                    "along": along,
                    "forward_bearing": forward_bearing,
                    "backward_bearing": (forward_bearing + math.pi) % (2 * math.pi),
                }
            )
        found.sort(key=lambda item: (item["distance"], item["segment"].id))
        return found

    def nearby(self, x: float, y: float, radius: float = DEFAULT_ROAD_VIEW_RADIUS) -> dict:
        if not _finite(x) or not _finite(y) or not _finite(radius) or radius <= 0:
            return {"available": False, "reason": "invalid_query"}
        found = self.nearest_segments(x, y, radius)
        if not found:
            return {
                "available": True,
                "map": self.map_id,
                "radius": round(float(radius), 2),
                "on_road": False,
                "distance": None,
                "nearest": None,
                "segments": [],
                "junctions": [],
                "endpoints": [],
            }
        nearest = found[0]
        segment_rows = []
        for item in found[:16]:
            segment = item["segment"]
            segment_rows.append(
                {
                    "id": segment.id,
                    "distance": round(item["distance"], 2),
                    "length": round(segment.length, 2),
                    "points": [[round(px, 2), round(py, 2)] for px, py in segment.points],
                    "near": [round(item["x"], 2), round(item["y"], 2)],
                    "along": round(item["along"], 2),
                    "bearing_to_end": round(item["forward_bearing"], 4),
                    "bearing_to_start": round(item["backward_bearing"], 4),
                    "start": segment.start,
                    "end": segment.end,
                }
            )
        junctions = []
        endpoints = []
        candidate_node_ids: set[int] = set()
        for key in _tiles_in_radius(x, y, radius):
            candidate_node_ids.update(self.node_tiles.get(key, ()))
        for node_id in candidate_node_ids:
            node = self.nodes.get(node_id)
            if node is None:
                continue
            if node.degree == 2:
                continue
            distance = math.hypot(node.x - x, node.y - y)
            if distance > radius:
                continue
            bearings = []
            for segment_id in node.segments:
                segment = self.segments_by_id.get(segment_id)
                if segment is None:
                    continue
                if segment.start == node.id and len(segment.points) >= 2:
                    neighbour = segment.points[1]
                elif segment.end == node.id and len(segment.points) >= 2:
                    neighbour = segment.points[-2]
                else:
                    continue
                bearings.append(
                    {
                        "segment": segment.id,
                        "bearing": round(_bearing(node.x, node.y, neighbour[0], neighbour[1]), 4),
                    }
                )
            row = {
                "id": node.id,
                "x": round(node.x, 2),
                "y": round(node.y, 2),
                "distance": round(distance, 2),
                "degree": node.degree,
                "bearings": sorted(bearings, key=lambda item: item["bearing"]),
            }
            (junctions if node.degree >= 3 else endpoints).append(row)
        junctions.sort(key=lambda row: (row["distance"], row["id"]))
        endpoints.sort(key=lambda row: (row["distance"], row["id"]))
        return {
            "available": True,
            "map": self.map_id,
            "radius": round(float(radius), 2),
            "on_road": nearest["distance"] <= DEFAULT_ON_ROAD_DISTANCE,
            "distance": round(nearest["distance"], 2),
            "nearest": {
                "x": round(nearest["x"], 2),
                "y": round(nearest["y"], 2),
                "segment": nearest["segment"].id,
                "along": round(nearest["along"], 2),
                "bearing_to_end": round(nearest["forward_bearing"], 4),
                "bearing_to_start": round(nearest["backward_bearing"], 4),
            },
            "segments": segment_rows,
            "junctions": junctions[:8],
            "endpoints": endpoints[:8],
        }

    def _segment_part(
        self,
        segment: RoadSegment,
        projection: dict,
        toward_end: bool,
    ) -> list[tuple[float, float]]:
        index = int(projection["piece"])
        projection_point = (float(projection["x"]), float(projection["y"]))
        points = list(segment.points)
        tail = points[index + 1 :] if toward_end else list(reversed(points[: index + 1]))
        result = [projection_point]
        for point in tail:
            if math.hypot(point[0] - result[-1][0], point[1] - result[-1][1]) > 1e-5:
                result.append(point)
        return result

    def _subpolyline(
        self,
        segment: RoadSegment,
        start_along: float,
        start_point: tuple[float, float],
        end_along: float,
        end_point: tuple[float, float],
    ) -> list[tuple[float, float]]:
        """Slice a segment between two points described by distance from its start."""
        cumulative = [0.0]
        for a, b in pairwise(segment.points):
            cumulative.append(cumulative[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
        if start_along <= end_along:
            result = [start_point]
            for vertex, along in zip(segment.points[1:], cumulative[1:], strict=True):
                if start_along + 1e-6 < along < end_along - 1e-6:
                    result.append(vertex)
            if math.hypot(end_point[0] - result[-1][0], end_point[1] - result[-1][1]) > 1e-5:
                result.append(end_point)
            return result
        return list(
            reversed(
                self._subpolyline(
                    segment,
                    end_along,
                    end_point,
                    start_along,
                    start_point,
                )
            )
        )

    def _oriented_segment_points(
        self, segment: RoadSegment, from_node: int
    ) -> list[tuple[float, float]]:
        if segment.start == from_node:
            return list(segment.points)
        return list(reversed(segment.points))

    def _junction_departure(
        self, node: RoadNode, heading: float, segment: int | None
    ) -> tuple[RoadSegment, bool, float] | None:
        choices = []
        for segment_id in node.segments:
            if segment is not None and segment_id != segment:
                continue
            branch = self.segments_by_id[segment_id]
            toward_end = branch.start == node.id
            points = self._oriented_segment_points(branch, node.id)
            first_step = next(
                (point for point in points[1:] if math.dist(points[0], point) > 1e-5),
                None,
            )
            if first_step is None:
                continue
            bearing = _bearing(*points[0], *first_step)
            difference = _angle_difference(heading, bearing)
            if segment is not None or difference < math.pi / 2 - 1e-6:
                choices.append((difference, segment_id, branch, toward_end, bearing))
        if not choices:
            return None
        _, _, branch, toward_end, bearing = min(choices)
        return branch, toward_end, bearing

    def _branch_progress(self, node_id, branch, heading, visited):
        """Measure forward progress beyond the first bend of a junction branch."""
        origin = self.nodes[node_id]
        remaining = ROAD_BRANCH_LOOKAHEAD
        seen = set()
        while branch.id not in seen:
            seen.add(branch.id)
            points = self._oriented_segment_points(branch, node_id)
            preview, distance = _trim_polyline(points, remaining)
            end_x, end_y = preview[-1]
            remaining -= distance
            node_id = branch.end if branch.start == node_id else branch.start
            if remaining <= 1e-5 or self.nodes[node_id].degree != 2:
                break
            _, next_id = next(edge for edge in self.node_adjacency[node_id] if edge[1] != branch.id)
            if next_id in visited:
                break
            branch = self.segments_by_id[next_id]
        return (end_x - origin.x) * math.cos(heading) + (end_y - origin.y) * math.sin(heading)

    def _road_entry(self, x, y, heading, max_snap, segment):
        found = self.nearest_segments(x, y, max_snap)
        if not found:
            return "no_nearby_road"
        if segment is not None:
            nearest = next((item for item in found if item["segment"].id == segment), None)
            if nearest is None:
                return "segment_not_nearby"
        else:
            nearest = found[0]
        current_segment = nearest["segment"]
        forward = nearest["forward_bearing"]
        backward = nearest["backward_bearing"]
        toward_end = heading is None or (
            _angle_difference(heading, forward) <= _angle_difference(heading, backward)
        )
        current_heading = heading if heading is not None else (forward if toward_end else backward)
        if heading is not None:
            # A snapped movement endpoint can land just short of a junction. Compare
            # its outgoing branches before projecting onto the incoming segment again.
            endpoints = (self.nodes.get(current_segment.start), self.nodes.get(current_segment.end))
            junction = min(
                (
                    node
                    for node in endpoints
                    if node is not None
                    and node.degree >= 3
                    and math.hypot(node.x - x, node.y - y) <= ROAD_JUNCTION_ARRIVAL_RADIUS
                ),
                key=lambda node: math.hypot(node.x - x, node.y - y),
                default=None,
            )
            if junction is not None:
                departure = self._junction_departure(junction, heading, segment)
                if departure is None:
                    return "no_road_in_heading"
                current_segment, toward_end, current_heading = departure
                nearest = {
                    "piece": 0 if toward_end else len(current_segment.points) - 2,
                    "x": junction.x,
                    "y": junction.y,
                    "distance": math.hypot(junction.x - x, junction.y - y),
                }

        return nearest, current_segment, toward_end, current_heading

    def trace(
        self,
        x: float,
        y: float,
        heading: float | None = None,
        *,
        max_yards: float = 50.0,
        stop_at_junction: bool = True,
        max_snap: float = DEFAULT_ROAD_SNAP,
        segment: int | None = None,
        continuation: RoadContinuation | None = None,
        with_continuation: bool = False,
    ) -> dict:
        if not _finite(x) or not _finite(y) or not _finite(max_yards) or max_yards <= 0:
            return {"found": False, "reason": "invalid_query"}
        if heading is not None and not _finite(heading):
            return {"found": False, "reason": "invalid_heading"}
        on_continuation = (
            continuation is not None
            and heading is not None
            and segment is None
            and continuation.near(self.map_id, x, y)
            and math.dist(continuation.point, (x, y)) <= max_snap
            and continuation.segment in self.segments_by_id
        )
        turn = _angle_difference(heading, continuation.heading) if on_continuation else None
        reversing = turn is not None and math.pi - turn < 1e-4
        resuming = turn is not None and (turn < 1e-4 or reversing)
        if resuming:
            current_segment = self.segments_by_id[continuation.segment]
            toward_end = continuation.toward_end != reversing
            _, px, py, piece, _, _, _ = _segment_projection(
                current_segment.points, *continuation.point
            )
            nearest = {"x": px, "y": py, "piece": piece, "distance": math.hypot(x - px, y - py)}
            start, end = current_segment.points[piece : piece + 2]
            current_heading = _bearing(*(start + end if toward_end else end + start))
            visited = set() if reversing else set(continuation.visited)
            visited.discard(current_segment.id)
        else:
            entry = self._road_entry(x, y, heading, max_snap, segment)
            if isinstance(entry, str):
                return {"found": False, "reason": entry}
            nearest, current_segment, toward_end, current_heading = entry
            visited = set()

        total = 0.0
        used_segments: list[int] = []
        source_segments: list[int] = []
        current_projection = nearest
        points: list[tuple[float, float]] = []
        stopped = "max_yards"
        stop_junction: dict | None = None

        while True:
            if current_segment.id in visited:
                stopped = "loop"
                break
            visited.add(current_segment.id)
            used_segments.append(current_segment.id)
            part = self._segment_part(current_segment, current_projection, toward_end)
            segment_length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(part))
            source_segments.extend(
                self._source_segments_along(
                    current_segment,
                    current_projection,
                    toward_end,
                    min(segment_length, max_yards - total),
                )
            )
            if len(points) > 1:
                part = part[1:]
            points.extend(part)
            if total + segment_length >= max_yards - 1e-6:
                trimmed, actual = _trim_polyline(points, max_yards)
                points = trimmed
                total = actual
                stopped = "max_yards"
                break
            departing = resuming and len(used_segments) == 1 and segment_length < 1e-5
            total += segment_length
            incoming = self._oriented_segment_points(
                current_segment,
                current_segment.start if toward_end else current_segment.end,
            )
            current_heading = _bearing(*incoming[-2], *incoming[-1])
            node_id = current_segment.end if toward_end else current_segment.start
            node = self.nodes.get(node_id)
            if node is None or node.degree == 1:
                stopped = "end_of_road"
                break
            candidates = [
                (other_node, other_segment)
                for other_node, other_segment in self.node_adjacency.get(node_id, [])
                if other_segment != current_segment.id and other_segment not in visited
            ]
            if not candidates:
                stopped = "loop"
                break
            if node.degree >= 3:
                chosen = None
                if (departing or not stop_at_junction) and current_heading is not None:
                    if reversing:
                        known_branches = [
                            edge for edge in candidates if edge[1] in continuation.visited
                        ]
                        candidates = known_branches or candidates
                    scored = []
                    for other_node, other_segment_id in candidates:
                        other = self.segments_by_id[other_segment_id]
                        oriented = self._oriented_segment_points(other, node_id)
                        if len(oriented) < 2:
                            continue
                        bearing = _bearing(
                            oriented[0][0], oriented[0][1], oriented[1][0], oriented[1][1]
                        )
                        difference = _angle_difference(current_heading, bearing)
                        progress = (
                            self._branch_progress(node_id, other, heading, visited)
                            if heading is not None and difference < math.pi / 2
                            else 0.0
                        )
                        if progress > 1e-5 or difference <= DEFAULT_ROAD_JUNCTION_TURN:
                            scored.append(
                                (-max(progress, 0), difference, other_segment_id, other_node)
                            )
                    if scored:
                        _, _, chosen_segment_id, chosen_node = min(scored)
                        chosen = (chosen_node, chosen_segment_id)
                if chosen is None:
                    stopped = "junction"
                    stop_junction = {
                        "id": node.id,
                        "x": round(node.x, 2),
                        "y": round(node.y, 2),
                        "degree": node.degree,
                    }
                    break
                other_node, other_segment_id = chosen
            else:
                other_node, other_segment_id = candidates[0]
            next_segment = self.segments_by_id.get(other_segment_id)
            if next_segment is None:
                stopped = "end_of_road"
                break
            next_points = self._oriented_segment_points(next_segment, node_id)
            if len(next_points) >= 2:
                current_heading = _bearing(
                    next_points[0][0], next_points[0][1], next_points[1][0], next_points[1][1]
                )
            current_segment = next_segment
            toward_end = next_segment.start == node_id
            current_projection = {
                "piece": 0 if toward_end else len(next_segment.points) - 2,
                "t": 0.0 if toward_end else 1.0,
                "x": node.x,
                "y": node.y,
            }
            if len(points) >= 2:
                points = (
                    points[:-1]
                    if math.hypot(points[-1][0] - node.x, points[-1][1] - node.y) <= 1e-4
                    else points
                )
                points.append((node.x, node.y))
            else:
                points.append((node.x, node.y))

        if (
            sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(points))
            >= max_yards - 1e-6
        ):
            stopped = "max_yards"
        next_leg = (
            RoadContinuation(
                self.map_id, heading, current_segment.id, toward_end, points[-1], frozenset(visited)
            )
            if with_continuation and heading is not None and points
            else None
        )
        return {
            "found": True,
            "entry": [round(nearest["x"], 2), round(nearest["y"], 2)],
            "points": [[round(px, 2), round(py, 2)] for px, py in points],
            "distance": round(total, 2),
            "stopped": stopped,
            "segments": source_segments,
            "junction": stop_junction,
            "start_distance": round(nearest["distance"], 2),
            **({"continuation": next_leg} if with_continuation else {}),
        }

    def route(
        self,
        start_x: float,
        start_y: float,
        goal_x: float,
        goal_y: float,
        *,
        start_snap: float = DEFAULT_ROAD_ROUTE_START_SNAP,
        goal_snap: float = DEFAULT_ROAD_ROUTE_GOAL_SNAP,
    ) -> dict:
        if not all(_finite(value) for value in (start_x, start_y, goal_x, goal_y)):
            return {"found": False, "reason": "invalid_query"}
        starts = self.nearest_segments(start_x, start_y, start_snap)[:8]
        goals = self.nearest_segments(goal_x, goal_y, goal_snap)[:8]
        if not starts or not goals:
            return {"found": False, "reason": "no_nearby_road"}

        def endpoint_costs(candidate: dict) -> dict[int, float]:
            segment = candidate["segment"]
            return {
                segment.start: candidate["along"],
                segment.end: segment.length - candidate["along"],
            }

        def build_points(
            start_candidate: dict,
            start_node: int,
            goal_candidate: dict,
            goal_node: int,
            path_segments: list[int],
        ) -> list[tuple[float, float]]:
            start_segment = start_candidate["segment"]
            goal_segment = goal_candidate["segment"]
            points = self._segment_part(
                start_segment,
                start_candidate,
                toward_end=start_node == start_segment.end,
            )
            current_node = start_node
            for segment_id in path_segments:
                segment = self.segments_by_id.get(segment_id)
                if segment is None:
                    continue
                for point in self._oriented_segment_points(segment, current_node):
                    if (
                        not points
                        or math.hypot(point[0] - points[-1][0], point[1] - points[-1][1]) > 1e-5
                    ):
                        points.append(point)
                current_node = segment.end if segment.start == current_node else segment.start
            goal_part = list(
                reversed(
                    self._segment_part(
                        goal_segment,
                        goal_candidate,
                        toward_end=goal_node == goal_segment.end,
                    )
                )
            )
            for point in goal_part:
                if (
                    not points
                    or math.hypot(point[0] - points[-1][0], point[1] - points[-1][1]) > 1e-5
                ):
                    points.append(point)
            return points

        best: tuple[dict, int, dict, int, list[int]] | None = None
        best_key: tuple[float, float, float] | None = None
        for start_candidate in starts:
            start_segment = start_candidate["segment"]
            for goal_candidate in goals:
                goal_segment = goal_candidate["segment"]
                if goal_segment.id != start_segment.id:
                    continue
                points = self._subpolyline(
                    start_segment,
                    start_candidate["along"],
                    (float(start_candidate["x"]), float(start_candidate["y"])),
                    goal_candidate["along"],
                    (float(goal_candidate["x"]), float(goal_candidate["y"])),
                )
                road_distance = sum(
                    math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(points)
                )
                snap_total = start_candidate["distance"] + goal_candidate["distance"]
                total = snap_total + road_distance
                key = (round(total, 6), round(snap_total, 6), -road_distance)
                if best_key is None or key < best_key:
                    best_key = key
                    best = (
                        start_candidate,
                        start_segment.start,
                        goal_candidate,
                        goal_segment.end,
                        [],
                    )

        goal_endpoints = [
            (goal_candidate, goal_node, cost)
            for goal_candidate in goals
            for goal_node, cost in endpoint_costs(goal_candidate).items()
        ]
        for start_candidate in starts:
            start_segment = start_candidate["segment"]
            for start_node, start_cost in endpoint_costs(start_candidate).items():
                distances = {start_node: start_cost}
                previous: dict[int, tuple[int, int]] = {}
                queue: list[tuple[float, int]] = [(start_cost, start_node)]
                while queue:
                    distance, node_id = heapq.heappop(queue)
                    if distance > distances.get(node_id, math.inf) + 1e-9:
                        continue
                    for other_node, segment_id in self.node_adjacency.get(node_id, []):
                        segment = self.segments_by_id.get(segment_id)
                        if segment is None:
                            continue
                        candidate = distance + segment.length
                        if candidate + 1e-9 < distances.get(other_node, math.inf):
                            distances[other_node] = candidate
                            previous[other_node] = (node_id, segment_id)
                            heapq.heappush(queue, (candidate, other_node))
                for goal_candidate, goal_node, goal_cost in goal_endpoints:
                    if goal_node not in distances:
                        continue
                    total = (
                        start_candidate["distance"]
                        + distances[goal_node]
                        + goal_cost
                        + goal_candidate["distance"]
                    )
                    road_distance = distances[goal_node] + goal_cost
                    snap_total = start_candidate["distance"] + goal_candidate["distance"]
                    key = (round(total, 6), round(snap_total, 6), -road_distance)
                    if best_key is not None and key >= best_key:
                        continue
                    path_segments = []
                    current = goal_node
                    while current != start_node:
                        parent = previous.get(current)
                        if parent is None:
                            path_segments = []
                            break
                        current, segment_id = parent
                        path_segments.append(segment_id)
                    path_segments.reverse()
                    best_key = key
                    best = (
                        start_candidate,
                        start_node,
                        goal_candidate,
                        goal_node,
                        path_segments,
                    )

        if best is None:
            return {"found": False, "reason": "no_road_connection"}
        start_candidate, start_node, goal_candidate, goal_node, path_segments = best
        points = build_points(start_candidate, start_node, goal_candidate, goal_node, path_segments)
        distance = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(points))
        start_segment = start_candidate["segment"]
        goal_segment = goal_candidate["segment"]
        if start_segment.id == goal_segment.id and not path_segments:
            points = self._subpolyline(
                start_segment,
                start_candidate["along"],
                (float(start_candidate["x"]), float(start_candidate["y"])),
                goal_candidate["along"],
                (float(goal_candidate["x"]), float(goal_candidate["y"])),
            )
            distance = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(points))
            segments = [start_segment.id]
        else:
            segments = []
            for segment_id in (start_segment.id, *path_segments, goal_segment.id):
                if not segments or segments[-1] != segment_id:
                    segments.append(segment_id)
        return {
            "found": True,
            "points": [[round(px, 2), round(py, 2)] for px, py in points],
            "distance": round(distance, 2),
            "segments": segments,
            "start_distance": round(start_candidate["distance"], 2),
            "goal_distance": round(goal_candidate["distance"], 2),
        }


class RoadBook:
    """Lazy per-map cache of prebaked road graphs."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.root = _roads_dir(data_dir)
        self._maps: dict[int, RoadMap | None] = {}
        self._routing: dict[int, tuple[RoadMap, dict[int, int]]] = {}

    def _path(self, map_id: int) -> Path | None:
        if self.root is None:
            return None
        for name in (f"{map_id:03d}.roads.json.gz", f"{map_id:03d}.roads.json"):
            candidate = self.root / name
            if candidate.is_file():
                return candidate
        return None

    def map(self, map_id: int) -> RoadMap | None:
        if map_id in self._maps:
            return self._maps[map_id]
        path = self._path(map_id)
        if path is None:
            self._maps[map_id] = None
            return None
        try:
            if path.suffix == ".gz":
                with gzip.open(path, "rt", encoding="utf-8") as file:
                    data = json.load(file)
            else:
                data = json.loads(path.read_text())
            road_map = RoadMap(map_id, data)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            road_map = None
        self._maps[map_id] = road_map
        return road_map

    def nearby(
        self, map_id: int, x: float, y: float, radius: float = DEFAULT_ROAD_VIEW_RADIUS
    ) -> dict:
        road_map = self.map(map_id)
        if road_map is None:
            return {
                "available": False,
                "map": map_id,
                "segments": [],
                "junctions": [],
                "endpoints": [],
            }
        return road_map.nearby(x, y, radius)

    def routing_map(self, map_id: int) -> RoadMap | None:
        if map_id not in self._routing:
            original = self.map(map_id)
            if original is None:
                return None
            self._routing[map_id] = original.compact()
        return self._routing[map_id][0]

    def trace(
        self, map_id: int, x: float, y: float, heading: float | None = None, **kwargs
    ) -> dict:
        road_map = self.routing_map(map_id)
        if road_map is None:
            return {"found": False, "reason": "no_road_data"}
        _, aliases = self._routing[map_id]
        segment = kwargs.get("segment")
        if segment in aliases:
            original = self.map(map_id)
            if not any(
                candidate["segment"].id == segment
                for candidate in original.nearest_segments(
                    x, y, kwargs.get("max_snap", DEFAULT_ROAD_SNAP)
                )
            ):
                return {"found": False, "reason": "segment_not_nearby"}
            kwargs["segment"] = aliases[segment]
        return road_map.trace(x, y, heading, **kwargs)

    def route(
        self, map_id: int, start_x: float, start_y: float, goal_x: float, goal_y: float, **kwargs
    ) -> dict:
        road_map = self.routing_map(map_id)
        if road_map is None:
            return {"found": False, "reason": "no_road_data"}
        return road_map.route(start_x, start_y, goal_x, goal_y, **kwargs)
