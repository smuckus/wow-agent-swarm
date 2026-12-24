#!/usr/bin/env python3
"""Audit baked road topology against client traces, terrain paint and the navmesh."""

from __future__ import annotations

import argparse
import json
import math
import runpy
from collections import Counter
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from wowswarm.navigation import Navigator
from wowswarm.roads import RoadBook

BAKE = runpy.run_path(str(Path(__file__).with_name("bake-roads.py")))
GRID = BAKE["GRID_SIZE"]
TILE_PIXELS = BAKE["FULL"]
RADIUS = 48
MAX_GAP = 24


def xy(node):
    return node.x, node.y


def oriented(segment, node):
    return segment.points if segment.start == node else segment.points[::-1]


def bearing(start, end):
    return math.atan2(end[1] - start[1], end[0] - start[0])


def angle_difference(one, two):
    return abs(math.remainder(one - two, math.tau))


def traces(inputs, book):
    sites = {}
    unmatched = Counter()
    failures = []
    files = set()
    for item in inputs:
        files.update(item.rglob("client.jsonl") if item.is_dir() else [item])
    for file in sorted(files):
        maps = {}
        pending = {}
        positions = {}
        with file.open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # A live trace may end with a partial line.
                journal = event.get("journal_id")
                kind = event.get("kind")
                if kind in {"entered_world", "teleported"} and "map" in event:
                    maps[journal] = event["map"]
                    pending.pop(journal, None)
                if kind in {
                    "entered_world",
                    "teleported",
                    "move_sample",
                    "move_finished",
                    "move_interrupted",
                    "road_finished",
                } and event.get("position"):
                    positions[journal] = event["position"]
                if kind == "road_started" and event.get("action") == "follow":
                    pending[journal] = event, positions.get(journal)
                if kind == "road_failed" and event.get("action") == "follow":
                    failures.append(
                        {
                            "agent": file.parent.name,
                            "map": maps.get(journal),
                            "t": event.get("t"),
                            "position": event.get("position"),
                            "reason": event.get("reason"),
                        }
                    )
                if kind != "road_finished" or event.get("action") != "follow":
                    continue
                started, approach = pending.pop(journal, ({}, None))
                pos = event.get("position")
                if (
                    not pos
                    or journal not in maps
                    or event.get("stopped") not in {"end_of_road", "loop"}
                ):
                    continue
                graph = book.map(maps[journal])
                if graph is None:
                    continue
                nearby = graph.nearest_segments(pos["x"], pos["y"], 9)
                nodes = {
                    graph.nodes[node_id]
                    for hit in nearby
                    for node_id in (hit["segment"].start, hit["segment"].end)
                    if graph.nodes[node_id].degree == 1
                }
                reported = started.get("segments") or []
                if reported:
                    matching = [node for node in nodes if reported[-1] in node.segments]
                    if matching:
                        nodes = matching
                node = min(
                    nodes, key=lambda n: math.dist(xy(n), (pos["x"], pos["y"])), default=None
                )
                if node and math.dist(xy(node), (pos["x"], pos["y"])) <= 9:
                    key = (graph.map_id, node.id)
                    site = sites.setdefault(
                        key,
                        {
                            "agents": Counter(),
                            "stops": Counter(),
                            "headings": Counter(),
                            "position": [pos["x"], pos["y"], pos["z"]],
                            "approaches": {},
                        },
                    )
                    site["agents"][file.parent.name] += 1
                    site["stops"][event["stopped"]] += 1
                    heading = started.get("heading")
                    if heading is not None:
                        site["headings"][str(heading)] += 1
                        if approach and len(site["approaches"]) < 32:
                            origin = (approach["x"], approach["y"])
                            key = f"{round(origin[0], 1)},{round(origin[1], 1)},{heading}"
                            site["approaches"].setdefault(
                                key, {"origin": origin, "heading": heading}
                            )
                else:
                    unmatched[event["stopped"]] += 1
    return sites, unmatched, failures


class Terrain:
    def __init__(self, root):
        self.archives = BAKE["Archives"](root / "mangosd/client-data/Data")
        self.lookup = BAKE["AreaLookup"](root / "mangosd/extracted-data")
        self.specs = {(spec.map_id, spec.area_id): spec for spec in BAKE["ZONE_ROADS"]}
        self.tile = lru_cache(maxsize=64)(self._decode_tile)

    def _decode_tile(self, map_id, zone, gy, gx):
        spec = self.specs.get((map_id, zone))
        raw = self.archives.adt(map_id, gy, gx) if spec else None
        if raw is None:
            return np.zeros((TILE_PIXELS, TILE_PIXELS), dtype=bool)
        return BAKE["decode_tile_road_mask"](raw, {tex.casefold() for tex in spec.textures})

    def paint(self, map_id, zone, x, y):
        x = np.asarray(x)
        y = np.asarray(y)
        tx, ty = 32 - (x + np.zeros_like(y)) / GRID, 32 - (y + np.zeros_like(x)) / GRID
        gx, gy = np.floor(tx).astype(int), np.floor(ty).astype(int)
        row, col = ((tx - gx) * TILE_PIXELS).astype(int), ((ty - gy) * TILE_PIXELS).astype(int)
        out = np.zeros(tx.shape, dtype=bool)
        for tile_y, tile_x in set(zip(gy.ravel(), gx.ravel(), strict=True)):
            sel = (gy == tile_y) & (gx == tile_x)
            out[sel] = self.tile(map_id, zone, tile_y, tile_x)[row[sel], col[sel]]
        return out

    def coverage(self, map_id, zone, first, second):
        offsets = np.linspace(0, 1, max(3, math.ceil(math.dist(first, second) * 2) + 1))
        return round(
            float(
                self.paint(
                    map_id,
                    zone,
                    first[0] + offsets * (second[0] - first[0]),
                    first[1] + offsets * (second[1] - first[1]),
                ).mean()
            ),
            3,
        )


def mesh(nav, map_id, first, second, z):
    heights = z if isinstance(z, tuple) else (z, z)
    snapped = [
        nav.nearest(map_id, (*point, height), (2, 2, 30))
        for point, height in zip((first, second), heights, strict=True)
    ]
    if any(
        p is None or math.dist(p[:2], point) > 2.5
        for p, point in zip(snapped, (first, second), strict=True)
    ):
        return {"status": "no_local_polygon", "snapped": snapped}
    route = nav.path(map_id, *snapped)
    return {
        "status": route.status,
        "length": round(route.length, 2),
        "snapped": snapped,
        "points": route.points,
    }


def near(graph, center, radius):
    hits = graph.nearest_segments(*center, radius)
    return [hit["segment"] for hit in hits]


def graph_candidates(graph):
    """List unconfirmed geometric candidates across the whole baked map."""
    forks, gaps = [], []
    for node in graph.nodes.values():
        if node.degree != 1:
            continue
        edge = graph.segments_by_id[node.segments[0]]
        junction = graph.nodes[edge.end if edge.start == node.id else edge.start]
        if junction.degree >= 3 and edge.length <= 12:
            forks.append({"node": node.id, "junction": junction.id, "segment": edge.id})
        points = oriented(edge, node.id)
        for nearby in near(graph, xy(node), MAX_GAP):
            for other_id in (nearby.start, nearby.end):
                other = graph.nodes[other_id]
                gap = math.dist(xy(node), xy(other))
                if other.id <= node.id or other.degree != 1 or not 0.1 < gap <= MAX_GAP:
                    continue
                if other.segments == node.segments:
                    continue
                other_edge = graph.segments_by_id[other.segments[0]]
                other_points = oriented(other_edge, other.id)
                direction = bearing(xy(node), xy(other))
                if (
                    angle_difference(bearing(points[1], points[0]), direction) <= math.pi / 3
                    and angle_difference(
                        bearing(other_points[1], other_points[0]), direction + math.pi
                    )
                    <= math.pi / 3
                ):
                    gaps.append((node.id, other.id))
    return {"short_spurs": forks, "facing_endpoints": sorted(set(gaps))}


def audit_global_gaps(graph, candidates, terrain, nav):
    checked = []
    for first_id, second_id in candidates:
        first, second = map(xy, (graph.nodes[first_id], graph.nodes[second_id]))
        locations = [
            terrain.lookup.locate(graph.map_id, dict(x=p[0], y=p[1], z=0)) for p in (first, second)
        ]
        coverage = max(
            (
                terrain.coverage(graph.map_id, loc["zone_id"], first, second)
                for loc in locations
                if loc is not None
            ),
            default=0,
        )
        row = {
            "nodes": [first_id, second_id],
            "points": [first, second],
            "yards": round(math.dist(first, second), 2),
            "paint_fraction": coverage,
        }
        if coverage >= 0.75:
            heights = tuple(nav.height(graph.map_id, (*p, 5000), 5000) for p in (first, second))
            if all(height is not None for height in heights):
                row["mesh"] = mesh(nav, graph.map_id, first, second, heights)
        checked.append(row)
    return checked


def path_paint(terrain, map_id, zone, points):
    legs = [(a, b, math.dist(a, b)) for a, b in pairwise(points)]
    distance = sum(length for _, _, length in legs)
    if not distance:
        return 0.0
    painted = sum(length * terrain.coverage(map_id, zone, a, b) for a, b, length in legs)
    return painted / distance


def clearance(terrain, map_id, zone, point):
    """Distance from this point to the edge of the original road paint."""
    offsets = np.arange(-12, 13, dtype=float) * 0.75
    paint = terrain.paint(map_id, zone, point[0] + offsets[:, None], point[1] + offsets[None, :])
    distance = np.hypot(offsets[:, None], offsets[None, :])
    return float(np.min(distance[~paint], initial=9.0))


def rank_spur(graph, candidate, terrain):
    map_id = graph.map_id
    node = graph.nodes[candidate["node"]]
    junction = graph.nodes[candidate["junction"]]
    endpoint, origin = xy(node), xy(junction)
    location = terrain.lookup.locate(map_id, dict(x=node.x, y=node.y, z=0))
    result = {
        **candidate,
        "point": endpoint,
        "length": graph.segments_by_id[candidate["segment"]].length,
    }
    if not location or (map_id, location["zone_id"]) not in terrain.specs:
        return {**result, "score": 0.0, "reason": "terrain unavailable"}
    zone = location["zone_id"]
    result.update(zone=location["zone"], zone_id=zone)
    branches = [
        graph.segments_by_id[sid]
        for other, sid in graph.node_adjacency[junction.id]
        if other != node.id and graph.nodes[other].degree > 1
    ]
    alternate_paint = sorted(
        (path_paint(terrain, map_id, zone, edge.points) for edge in branches), reverse=True
    )
    if len(alternate_paint) < 2:
        return {**result, "score": 0.0, "reason": "no two through edges"}
    through = alternate_paint[1]
    spur = oriented(graph.segments_by_id[candidate["segment"]], junction.id)
    spur_paint = path_paint(terrain, map_id, zone, spur)
    outgoing = bearing(spur[-2], endpoint)
    ahead = endpoint[0] + 7 * math.cos(outgoing), endpoint[1] + 7 * math.sin(outgoing)
    beyond = terrain.coverage(map_id, zone, endpoint, ahead)
    origin_clearance = clearance(terrain, map_id, zone, origin)
    tip_clearance = clearance(terrain, map_id, zone, endpoint)
    # Close to the centerline of a supported bend and ending at its paint edge
    # is a stronger signal than length alone. Missing paint is a separate signal.
    side = max(0.0, 1 - tip_clearance / max(1.0, origin_clearance))
    proximity = min(1.0, (origin_clearance + 2) / max(1.0, result["length"]))
    score = through * ((1 - spur_paint) + (1 - beyond) * side * proximity)
    return {
        **result,
        "score": round(score, 4),
        "through_paint": round(through, 3),
        "spur_paint": round(spur_paint, 3),
        "paint_ahead": beyond,
        "junction_clearance": round(origin_clearance, 2),
        "tip_clearance": round(tip_clearance, 2),
    }


def shortlist_spurs(graph, candidates, terrain, nav, limit, traces):
    ranked = []
    for candidate in candidates:
        row = rank_spur(graph, candidate, terrain)
        trace = traces.get((graph.map_id, row["node"]), {})
        row["observed_stops"] = sum(trace.get("stops", {}).values())
        ranked.append(row)
    ranked.sort(key=lambda row: (-row["observed_stops"], -row["score"], row["node"]))
    for row in ranked[:limit]:
        endpoint = row["point"]
        junction = xy(graph.nodes[row["junction"]])
        heights = tuple(nav.height(graph.map_id, (*p, 5000), 5000) for p in (junction, endpoint))
        if all(height is not None for height in heights):
            row["mesh"] = mesh(nav, graph.map_id, junction, endpoint, heights)
    return ranked


def audit_site(graph, node, trace, terrain, nav):
    endpoint = xy(node)
    z = trace["position"][2]
    location = terrain.lookup.locate(graph.map_id, dict(zip("xyz", (*endpoint, z), strict=True)))
    location = location or {"zone_id": None, "zone": None}
    zone = location["zone_id"]
    segment = graph.segments_by_id[node.segments[0]]
    junction = graph.nodes[segment.end if segment.start == node.id else segment.start]
    center = xy(junction)
    chain_start, chain = graph.terminal_chain(node.id)
    chain_paint = {}
    for sid in chain:
        road = graph.segments_by_id[sid]
        painted = sum(
            terrain.coverage(graph.map_id, zone, a, b) * math.dist(a, b)
            for a, b in pairwise(road.points)
        )
        length = sum(math.dist(a, b) for a, b in pairwise(road.points))
        chain_paint[sid] = round(painted / length, 3) if length else None
    outward = oriented(segment, node.id)
    outgoing = bearing(outward[1], endpoint)
    branches = [
        oriented(graph.segments_by_id[sid], junction.id)
        for sid in junction.segments
        if sid != segment.id
    ]
    neighbors = near(graph, endpoint, RADIUS)
    breaks = []
    for other_id in sorted({n for s in neighbors for n in (s.start, s.end)} - {node.id}):
        other = graph.nodes[other_id]
        gap = math.dist(endpoint, xy(other))
        if other.degree != 1 or not 0.1 < gap <= MAX_GAP or other.segments == node.segments:
            continue
        other_points = oriented(graph.segments_by_id[other.segments[0]], other_id)
        gap_heading = bearing(endpoint, xy(other))
        align = [
            round(math.degrees(angle_difference(outgoing, gap_heading))),
            round(
                math.degrees(
                    angle_difference(bearing(other_points[1], xy(other)), gap_heading + math.pi)
                )
            ),
        ]
        coverage = terrain.coverage(graph.map_id, zone, endpoint, xy(other))
        breaks.append(
            {
                "node": other.id,
                "point": xy(other),
                "gap": round(gap, 2),
                "angles": align,
                "paint_fraction": coverage,
                "mesh": mesh(nav, graph.map_id, endpoint, xy(other), z),
            }
        )
    beyond = endpoint[0] + 8 * math.cos(outgoing), endpoint[1] + 8 * math.sin(outgoing)
    return {
        "map": graph.map_id,
        "zone": location["zone"],
        "zone_id": zone,
        "node": node.id,
        "point": endpoint,
        "trace": trace,
        "segment": segment.id,
        "segment_yards": segment.length,
        "junction": junction.id,
        "junction_degree": junction.degree,
        "terminal_chain": chain,
        "chain_paint": chain_paint,
        "chain_start_mesh": mesh(nav, graph.map_id, xy(chain_start), endpoint, z),
        "branch_points": branches,
        "paint_beyond_tip": terrain.coverage(graph.map_id, zone, endpoint, beyond),
        "branch_mesh": mesh(nav, graph.map_id, center, endpoint, z),
        "nearby_endpoints": sorted(breaks, key=lambda item: item["gap"]),
    }


def replay_site(before, after, site):
    endpoint = site["point"]
    report = []
    for sample in site["trace"]["approaches"].values():
        origin = sample["origin"]
        heading = sample["heading"]
        initial = before.trace(*origin, heading, max_yards=100, stop_at_junction=False)
        points = initial.get("points")
        if initial.get("stopped") != "end_of_road" or not points:
            continue
        if math.dist(points[-1], endpoint) > 2:
            continue
        revised = after.trace(*origin, heading, max_yards=100, stop_at_junction=False)
        report.append({**sample, "before": initial, "after": revised})
    return report


def render_site(img, graph, site, terrain, *, show_graph=True, radius=RADIUS):
    center = site["point"]
    size = img.width
    delta = np.linspace(-radius, radius, size)
    paint = terrain.paint(
        graph.map_id, site["zone_id"], center[0] - delta[:, None], center[1] - delta[None, :]
    )
    pixels = np.where(paint[:, :, None], [185, 160, 121], [26, 43, 40]).astype(np.uint8)
    img.paste(Image.fromarray(pixels))
    if not show_graph:
        return
    draw = ImageDraw.Draw(img)

    def project(point):
        return tuple(
            (origin - value + radius) * (size - 1) / (2 * radius)
            for origin, value in zip(center[::-1], point[::-1], strict=True)
        )

    for segment in near(graph, center, radius * math.sqrt(2)):
        if segment.id != site["segment"]:
            draw.line([project(p) for p in segment.points], fill="#66e6da", width=3)
    focus = graph.segments_by_id[site["segment"]]
    points = [project(point) for point in focus.points]
    draw.line(points, fill="#2d1811", width=9)
    draw.line(points, fill="#ff795e", width=5)
    for candidate in site["nearby_endpoints"]:
        x, y = project(candidate["point"])
        draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill="#f1db8d")
        draw.text((x + 5, y - 5), str(candidate["node"]), fill="white")
    x, y = project(center)
    draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill="#ff795e", outline="#2d1811", width=2)


def render_shortlist(graph, ranked, terrain, output, limit):
    selected = [row for row in ranked[:limit] if "zone_id" in row]
    if not selected:
        return
    columns = 3
    cell_size, stride = 300, 338
    height = math.ceil(len(selected) / columns) * stride + 55
    overview = Image.new("RGB", (columns * cell_size, height), "#192529")
    draw = ImageDraw.Draw(overview)
    draw.text((8, 8), f"Road spur shortlist | Map {graph.map_id}", fill="white")
    legend = "Tan original road paint   Cyan graph   Red flagged spur   Mesh result below"
    draw.text((8, 28), legend, fill="#d0dcd9")
    for index, row in enumerate(selected, 1):
        panel = Image.new("RGB", (cell_size - 4, cell_size - 4))
        render_site(panel, graph, {**row, "nearby_endpoints": []}, terrain)
        x = ((index - 1) % columns) * cell_size
        y = ((index - 1) // columns) * stride + 50
        overview.paste(panel, (x, y))
        result = row.get("mesh", {}).get("status", "unavailable")
        draw.text(
            (x + 4, y + cell_size), f"{index}. {row['zone']}  |  node {row['node']}", fill="white"
        )
        draw.text(
            (x + 4, y + cell_size + 14),
            f"Mesh {result}  |  Live stops {row['observed_stops']}",
            fill="#d0dcd9",
        )
    overview.save(output / f"shortlist-{graph.map_id}.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", type=Path, nargs="*")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--road-dir", type=Path, help="use a staged road graph with the same terrain"
    )
    parser.add_argument("--nav-url", default="http://127.0.0.1:8090")
    parser.add_argument("--min-stops", type=int, default=2)
    parser.add_argument("--graph-candidates", action="store_true")
    parser.add_argument(
        "--rank-spurs",
        type=int,
        metavar="NAV_CHECKS_PER_MAP",
        help="rank all spurs by terrain and nav-check the first N per map",
    )
    parser.add_argument("--compare-roads", type=Path, help="replay approaches on a staged bake")
    args = parser.parse_args()
    if not args.traces and not args.graph_candidates and args.rank_spurs is None:
        parser.error("supply traces, --graph-candidates, or --rank-spurs")
    if args.rank_spurs is not None and args.rank_spurs < 0:
        parser.error("--rank-spurs must be nonnegative")
    args.output.mkdir(parents=True, exist_ok=True)
    book, nav, terrain = (
        RoadBook(args.road_dir or args.data_dir),
        Navigator(args.nav_url),
        Terrain(args.data_dir),
    )
    sites, unmatched, failures = traces(args.traces, book)
    comparison = RoadBook(args.compare_roads) if args.compare_roads else None
    audits = []
    for (map_id, node_id), trace in sorted(
        sites.items(), key=lambda pair: -sum(pair[1]["stops"].values())
    ):
        if sum(trace["stops"].values()) < args.min_stops:
            continue
        graph = book.map(map_id)
        site = audit_site(graph, graph.nodes[node_id], trace, terrain, nav)
        if comparison:
            revised = comparison.map(map_id)
            if revised is not None:
                site["replays"] = replay_site(graph, revised, site)
        audits.append(site)
        panel = Image.new("RGB", (480, 480))
        render_site(panel, graph, site, terrain)
        panel.save(args.output / f"{map_id}-{node_id}.png")
    report = {
        "sites": audits,
        "matched_sites": len(sites),
        "unmatched_stops": unmatched,
        "pre_movement_failures": failures,
    }
    if args.graph_candidates or args.rank_spurs is not None:
        candidates = {}
        for map_id in (0, 1):
            graph = book.map(map_id)
            if graph is None:
                continue
            entry = graph_candidates(graph)
            entry["gap_evidence"] = audit_global_gaps(
                graph, entry["facing_endpoints"], terrain, nav
            )
            if args.rank_spurs is not None:
                ranked = shortlist_spurs(
                    graph, entry["short_spurs"], terrain, nav, args.rank_spurs, sites
                )
                entry["ranked_spurs"] = ranked
                render_shortlist(graph, ranked, terrain, args.output, args.rank_spurs)
            candidates[map_id] = entry
        report["unconfirmed_graph_candidates"] = candidates
    (args.output / "audit.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"Audited {len(audits)} of {len(sites)} matched road endpoints")


if __name__ == "__main__":
    main()
