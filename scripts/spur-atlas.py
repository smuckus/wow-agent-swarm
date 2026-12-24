#!/usr/bin/env python3
"""Render private in-game maps of short dead-end road branches."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance

from wowswarm.dashboard.areas import AreaLookup
from wowswarm.roads import RoadBook

CONTINENTS = {0: "Eastern Kingdoms", 1: "Kalimdor"}


def branches(graph, lookup, cutoff):
    for node, junction, chain, length in graph.short_terminal_branches(cutoff):
        area = lookup.locate(graph.map_id, {"x": node.x, "y": node.y, "z": 0})
        if not area:
            raise ValueError(f"road endpoint {graph.map_id}:{node.id} has no mapped area")
        yield {
            "node": node.id,
            "point": [node.x, node.y],
            "junction": junction.id,
            "segments": chain,
            "yards": round(length, 3),
            "zone": area["zone"],
            "zone_id": area["zone_id"],
        }


def render(art, frame, graph, spurs, destination, *, overview=False):
    with Image.open(art) as source:
        picture = source.convert("RGB")
    width, height = picture.size
    scale = (1500 if overview else 1800) / width
    picture = picture.resize(
        (round(width * scale), round(height * scale)), Image.Resampling.LANCZOS
    )
    picture = ImageEnhance.Brightness(picture).enhance(0.77)
    width, height = picture.size
    draw = ImageDraw.Draw(picture)

    def project(point):
        x, y = point
        return (
            (frame.left - y) * (width - 1) / (frame.left - frame.right),
            (frame.top - x) * (height - 1) / (frame.top - frame.bottom),
        )

    if not overview:
        for edge in graph.segments:
            points = [project(point) for point in edge.points]
            xs, ys = zip(*points, strict=True)
            if max(xs) < 0 or min(xs) >= width or max(ys) < 0 or min(ys) >= height:
                continue
            draw.line(points, fill="#1b2f2d", width=4)
            draw.line(points, fill="#8ad1c6", width=2)
        for branch in spurs:
            for sid in branch["segments"]:
                points = [project(point) for point in graph.segments_by_id[sid].points]
                draw.line(points, fill="#351e17", width=8)
                draw.line(points, fill="#ff8168", width=4)

    radius = 4 if overview else 5
    for branch in spurs:
        x, y = project(branch["point"])
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError(f"spur {graph.map_id}:{branch['node']} is outside the map frame")
        draw.ellipse(
            (x - radius, y - radius, x + radius, y + radius),
            fill="#ff8168",
            outline="#301f1a",
            width=2,
        )
    picture.save(destination, quality=90, optimize=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cutoff", type=float, default=12)
    args = parser.parse_args()
    if not math.isfinite(args.cutoff) or args.cutoff <= 0:
        parser.error("--cutoff must be a positive finite number")
    lookup = AreaLookup(args.data_dir / "mangosd/extracted-data")
    book = RoadBook(args.data_dir)
    art = args.data_dir / "dashboard/zone-art"
    args.output.mkdir(parents=True, exist_ok=True)
    result = {"cutoff": args.cutoff, "continents": []}
    for map_id, name in CONTINENTS.items():
        graph = book.map(map_id)
        if graph is None:
            raise ValueError(f"missing road graph for {name}")
        all_spurs = list(branches(graph, lookup, args.cutoff))
        by_area = defaultdict(list)
        for branch in all_spurs:
            by_area[branch["zone_id"]].append(branch)
        continent = {"id": str(map_id), "name": name, "count": len(all_spurs), "zones": []}
        render(
            art / f"{map_id}-0.jpg",
            lookup.frames[map_id, 0],
            graph,
            all_spurs,
            args.output / f"{map_id}.jpg",
            overview=True,
        )
        for area_id, spurs in by_area.items():
            key = f"{map_id}-{area_id}"
            render(
                art / f"{key}.jpg",
                lookup.frames[map_id, area_id],
                graph,
                spurs,
                args.output / f"{key}.jpg",
            )
            continent["zones"].append(
                {
                    "id": key,
                    "name": spurs[0]["zone"],
                    "count": len(spurs),
                    "branches": spurs,
                }
            )
        continent["zones"].sort(key=lambda zone: zone["name"])
        result["continents"].append(continent)
        print(f"{name}: {len(all_spurs)} branches across {len(by_area)} zones")
    (args.output / "index.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
