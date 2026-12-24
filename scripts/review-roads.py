#!/usr/bin/env python3
"""Serve a private road audit shortlist and collect ratings over the LAN."""

from __future__ import annotations

import argparse
import json
import runpy
import sqlite3
from contextlib import closing
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).parent
OPTIONS = {
    "false_spur": ("False spur", "An extraction artifact that should be removed."),
    "real_branch": ("Real branch", "A genuine lane, entrance, or dead end."),
    "unsure": ("Unsure", "The map doesn’t give me enough evidence."),
}
MAPS = {"0": "Eastern Kingdoms", "1": "Kalimdor"}


def zone_overlay(art, frame, graph, spur_id, endpoint):
    """Project the road graph into the full in-game zone map."""
    from PIL import Image, ImageDraw, ImageFont

    with Image.open(art) as source:
        picture = source.convert("RGB")
    picture.thumbnail((1000, 800))
    width, height = picture.size
    draw = ImageDraw.Draw(picture)

    def project(point):
        x, y = point
        return (
            (frame.left - y) * (width - 1) / (frame.left - frame.right),
            (frame.top - x) * (height - 1) / (frame.top - frame.bottom),
        )

    for segment in graph.segments:
        points = [project(point) for point in segment.points]
        xs, ys = zip(*points, strict=True)
        if max(xs) < 0 or min(xs) >= width or max(ys) < 0 or min(ys) >= height:
            continue
        draw.line(points, fill="#1d302d", width=4)
        draw.line(points, fill="#66e6da", width=2)

    focus = [project(point) for point in graph.segments_by_id[spur_id].points]
    draw.line(focus, fill="#ff795e", width=5)
    x, y = project(endpoint)
    radius = 15
    bounds = x - radius, y - radius, x + radius, y + radius
    draw.ellipse(bounds, outline="#241a18", width=7)
    draw.ellipse(bounds, outline="#ff795e", width=4)
    font = ImageFont.load_default(size=17)
    text = "Branch under review"
    tw = draw.textlength(text, font=font)
    lx = min(max(5, x + 21), width - tw - 14)
    ly = min(max(5, y - 32), height - 27)
    draw.rounded_rectangle((lx, ly, lx + tw + 12, ly + 23), radius=4, fill="#162522")
    draw.text((lx + 6, ly + 2), text, font=font, fill="#fff0e3")
    return picture


def prepare(audit_file: Path, data_dir: Path, road_dir: Path, output: Path):
    from PIL import Image

    from wowswarm.roads import RoadBook

    audit = runpy.run_path(str(HERE / "audit-roads.py"))
    source = json.loads(audit_file.read_text())["unconfirmed_graph_candidates"]
    book, terrain = RoadBook(road_dir), audit["Terrain"](data_dir)
    assets = output / "maps"
    assets.mkdir(parents=True, exist_ok=True)
    cases = []
    for map_id, candidates in source.items():
        graph = book.map(int(map_id))
        for row in candidates["ranked_spurs"]:
            if "mesh" not in row:
                continue
            node = graph.nodes[row["node"]]
            if [node.x, node.y] != row["point"]:
                raise ValueError("the audit and road graph must use the same bake")
            key = f"{map_id}-{node.id}"
            entry = {
                "id": key,
                "map": map_id,
                "zone": row["zone"],
                "segment": row["segment"],
                "length": row["length"],
                "branch_paint": row.get("spur_paint"),
                "through_paint": row.get("through_paint"),
                "mesh": row["mesh"]["status"],
                "stops": row["observed_stops"],
                "points": graph.segments_by_id[row["segment"]].points,
            }
            for kind in ("overlay", "paint"):
                panel = Image.new("RGB", (640, 640))
                audit["render_site"](
                    panel,
                    graph,
                    {**row, "nearby_endpoints": []},
                    terrain,
                    show_graph=kind == "overlay",
                    radius=26,
                )
                panel.save(assets / f"{key}-{kind}.png")
            zone_id = row["zone_id"]
            art = data_dir / "dashboard" / "zone-art" / f"{map_id}-{zone_id}.jpg"
            frame = terrain.lookup.frames[(int(map_id), zone_id)]
            zone_overlay(art, frame, graph, row["segment"], row["point"]).save(
                assets / f"{key}-zone.png"
            )
            cases.append(entry)
    if not cases:
        raise ValueError("the audit contains no navmesh-checked spurs")
    (output / "cases.json").write_text(json.dumps(cases, indent=2) + "\n")
    print(f"Prepared {len(cases)} review cases")


class Review:
    def __init__(self, directory: Path):
        self.directory = directory
        self.cases = {
            case["id"]: case for case in json.loads((directory / "cases.json").read_text())
        }
        atlas = directory / "atlas" / "index.json"
        self.atlas = json.loads(atlas.read_text()) if atlas.is_file() else None
        self.path = directory / "ratings.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS ratings (
                    case_id TEXT PRIMARY KEY,
                    verdict TEXT NOT NULL,
                    note TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

    def ratings(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return {
                row["case_id"]: dict(row)
                for row in db.execute("SELECT * FROM ratings ORDER BY case_id")
                if row["case_id"] in self.cases
            }

    def save(self, key, verdict, note):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """INSERT INTO ratings (case_id, verdict, note) VALUES (?, ?, ?)
                ON CONFLICT(case_id) DO UPDATE SET verdict=excluded.verdict,
                note=excluded.note, updated_at=CURRENT_TIMESTAMP""",
                (key, verdict, note),
            )

    def next_case(self, ratings, current=None):
        keys = list(self.cases)
        if current:
            index = keys.index(current) + 1
            keys = keys[index:] + keys[:index]
        return next((key for key in keys if key not in ratings), None)


def page(title, body, rated=None, total=None, notice=""):
    progress = (
        f'<span class="count">{rated} of {total} rated</span>'
        f'<progress aria-label="Review progress" value="{rated}" max="{total}"></progress>'
        if total is not None
        else ""
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{escape(title)} · Road review</title><link rel="stylesheet" href="/review.css">
</head><body>
<header><div class="shell mast">
<a class="brand" href="/queue">Road review</a>
{progress}
</div></header>
<main class="shell">{notice}{body}</main></body></html>"""


def queue(review, ratings):
    parts = []
    for map_id, name in MAPS.items():
        links = []
        for key, case in review.cases.items():
            if case["map"] != map_id:
                continue
            status = OPTIONS[ratings[key]["verdict"]][0] if key in ratings else "Pending"
            links.append(
                f'<li><a href="/case/{key}"><span>{escape(case["zone"])}'
                f" <small>Node {escape(key)}</small></span>"
                f'<span class="badge">{status}</span></a></li>'
            )
        if links:
            parts.append(
                f'<section><h2>{name}</h2><ul class="cases">{"".join(links)}</ul></section>'
            )
    next_key = review.next_case(ratings)
    action = (
        f'<a class="primary" href="/case/{next_key}">Review next spur</a>'
        if next_key
        else '<p class="notice">All shortlisted spurs have a rating.</p>'
    )
    atlas_link = '<a href="/atlas/">View all spurs on the map</a>' if review.atlas else ""
    return (
        '<div class="intro"><h1>Road spur shortlist</h1>'
        "<p>Compare the extracted graph with the original terrain paint and rate each branch.</p>"
        f'<div class="row">{action}<a href="/ratings.json" download="road-ratings.json">'
        f"Download ratings</a>{atlas_link}</div></div>" + "".join(parts)
    )


def case_page(review, ratings, key):
    case = review.cases[key]
    keys = list(review.cases)
    index = keys.index(key)
    existing = ratings.get(key, {})
    previous = f'<a href="/case/{keys[index - 1]}">Previous case</a>' if index else ""
    following = f'<a href="/case/{keys[index + 1]}">Next case</a>' if index + 1 < len(keys) else ""
    choices = []
    for code, (label, description) in OPTIONS.items():
        checked = " checked" if existing.get("verdict") == code else ""
        choices.append(
            f'<label class="choice"><input type="radio" name="verdict" value="{code}"'
            f"{checked} required><span><strong>{label}</strong>"
            f"<small>{description}</small></span></label>"
        )
    image = f"/maps/{key}"
    mesh = escape(case["mesh"].replace("_", " "))
    note = escape(existing.get("note", ""))
    return f"""<nav class="row case-nav" aria-label="Case navigation">
<a href="/queue">All cases</a><span>{index + 1} / {len(keys)}</span>{previous}{following}</nav>
<h1>{escape(case["zone"])}</h1>
<p class="context">{MAPS[case["map"]]} · Node {escape(key)} · {case["length"]:.1f} yd branch</p>
<div class="case-layout">
<section aria-label="Terrain comparison" class="panel">
<p class="rating-guide">Rate the short <strong>red branch</strong>.
Cyan shows the surrounding roads.</p>
<div class="map-switch" role="group" aria-label="Map layers">
<input type="radio" name="view" id="overlay" checked>
<label for="overlay">Road overlay</label>
<input type="radio" name="view" id="paint">
<label for="paint">Terrain paint</label>
<input type="radio" name="view" id="zone">
<label for="zone">Zone map</label>
<div class="views">
<img class="overlay" src="{image}-overlay.png"
 alt="Extracted road graph, with the flagged spur in red">
<img class="paint" src="{image}-paint.png" alt="Original terrain road paint without the graph">
<img class="zone" src="{image}-zone.png" alt="In-game zone map with a red ring around the branch">
</div>
<div class="legend"><span class="swatch spur"></span> Flagged spur
<span class="swatch road"></span> Road graph
<span class="swatch terrain"></span> Terrain paint</div>
<div class="view-links">
<a class="overlay full" href="{image}-overlay.png">Open full-size overlay</a>
<a class="paint full" href="{image}-paint.png">Open full-size terrain paint</a>
<a class="zone full" href="{image}-zone.png">Open full-size zone map</a>
</div></div>
</section>
<section class="panel decision" aria-label="Rate this spur">
<dl class="evidence"><div><dt>Navmesh</dt><dd>{mesh}</dd></div>
<div><dt>Recorded stops</dt><dd>{case["stops"]}</dd></div></dl>
<form action="/case/{key}" method="post"><fieldset>
<legend>Does the red branch represent a real road?</legend>
{"".join(choices)}</fieldset>
<label class="notes" for="note">Notes <span>optional</span></label>
<textarea id="note" name="note" maxlength="600" rows="3">{note}</textarea>
<button class="primary" type="submit">Save and review next</button>
</form></section></div>"""


def atlas_page(atlas, zone=None):
    cutoff = atlas["cutoff"]
    if zone:
        key, name, count = zone["id"], escape(zone["name"]), zone["count"]
        return page(
            name,
            f"""
<nav class="row case-nav"><a href="/atlas/">All spur maps</a></nav>
<h1>{name}</h1>
<p class="context">{count} dead-end branches shorter than {cutoff:g} yd</p>
<figure class="atlas-picture">
<a href="/atlas/images/{key}.jpg">
<img src="/atlas/images/{key}.jpg" alt="Road map of {name} with short dead-end branches in salmon">
</a>
<figcaption>Salmon marks short branches. Cyan shows the surrounding road graph.
<a href="/atlas/images/{key}.jpg">Open full-size map</a></figcaption>
</figure>""",
        )

    total = sum(continent["count"] for continent in atlas["continents"])
    sections = []
    for continent in atlas["continents"]:
        key, name, count = continent["id"], escape(continent["name"]), continent["count"]
        links = "".join(
            f'<li><a href="/atlas/zone/{zone["id"]}">{escape(zone["name"])}'
            f'<span class="badge">{zone["count"]}</span></a></li>'
            for zone in continent["zones"]
        )
        sections.append(f"""
<section class="atlas-region"><h2>{name} <small>{count}</small></h2>
<figure class="atlas-picture">
<a href="/atlas/images/{key}.jpg">
<img src="/atlas/images/{key}.jpg" alt="{name}, with all short dead ends marked">
</a>
</figure><ul class="cases atlas-zones">{links}</ul></section>""")
    return page(
        "Spur atlas",
        f"""
<nav class="row case-nav"><a href="/queue">Rating queue</a></nav>
<h1>Short dead-end roads</h1>
<p class="context">{total:,} branches shorter than {cutoff:g} yd, measured from tip to first
junction. Select a zone for a closer view.</p>
<div class="atlas-grid">{"".join(sections)}</div>""",
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "RoadReview"

    def send_body(self, content, mime, status=HTTPStatus.OK):
        data = content.encode("utf-8") if isinstance(content, str) else content
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self'; img-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, path):
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", path)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def allowed(self):
        if self.headers.get("Host") != self.server.authority or not any(
            ip_address(self.client_address[0]) in network for network in self.server.networks
        ):
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        return True

    def serve_atlas(self, path, review):
        atlas = review.atlas
        if not atlas:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        zones = {
            zone["id"]: zone for continent in atlas["continents"] for zone in continent["zones"]
        }
        if path in {"/atlas", "/atlas/"}:
            self.send_body(atlas_page(atlas), "text/html; charset=utf-8")
            return
        if path.startswith("/atlas/images/") and path.endswith(".jpg"):
            key = path.removeprefix("/atlas/images/").removesuffix(".jpg")
            if key in zones or any(continent["id"] == key for continent in atlas["continents"]):
                self.send_body(
                    (review.directory / "atlas" / f"{key}.jpg").read_bytes(), "image/jpeg"
                )
                return
        if path.startswith("/atlas/zone/"):
            key = path.removeprefix("/atlas/zone/")
            if key in zones:
                self.send_body(atlas_page(atlas, zones[key]), "text/html; charset=utf-8")
                return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_GET(self):
        if not self.allowed():
            return
        review = self.server.review
        url = urlsplit(self.path)
        path = url.path
        if path == "/atlas" or path.startswith("/atlas/"):
            self.serve_atlas(path, review)
            return
        if path == "/review.css":
            self.send_body((HERE / "road-review.css").read_bytes(), "text/css; charset=utf-8")
            return
        if path.startswith("/maps/"):
            key, _, kind = path.removeprefix("/maps/").rpartition("-")
            if key in review.cases and kind in {"overlay.png", "paint.png", "zone.png"}:
                self.send_body(
                    (review.directory / "maps" / f"{key}-{kind}").read_bytes(), "image/png"
                )
                return
        ratings = review.ratings()
        if path == "/ratings.json":
            rows = [{**review.cases[key], **value} for key, value in ratings.items()]
            self.send_body(json.dumps(rows, indent=2) + "\n", "application/json")
            return
        if path == "/":
            key = review.next_case(ratings)
            self.redirect(f"/case/{key}" if key else "/queue")
            return
        key = path.removeprefix("/case/")
        notice = '<p class="notice" role="status">Rating saved.</p>' if url.query == "saved" else ""
        if path == "/queue":
            title, body = "Shortlist", queue(review, ratings)
        elif path.startswith("/case/") and key in review.cases:
            title, body = review.cases[key]["zone"], case_page(review, ratings, key)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_body(
            page(title, body, len(ratings), len(review.cases), notice), "text/html; charset=utf-8"
        )

    def do_POST(self):
        if not self.allowed():
            return
        if self.headers.get("Origin") != f"http://{self.server.authority}":
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        review = self.server.review
        key = self.path.removeprefix("/case/")
        if not self.path.startswith("/case/") or key not in review.cases:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 8192:
                raise ValueError
            form = parse_qs(self.rfile.read(length).decode("utf-8"), max_num_fields=2)
            (verdict,) = form["verdict"]
            (note,) = form.get("note", [""])
            if verdict not in OPTIONS or len(note) > 600:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        review.save(key, verdict, note.strip())
        next_key = review.next_case(review.ratings(), key)
        self.redirect(f"/case/{next_key}?saved" if next_key else "/queue?saved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare")
    build.add_argument("audit", type=Path)
    build.add_argument("output", type=Path)
    build.add_argument("--data-dir", type=Path, required=True)
    build.add_argument("--road-dir", type=Path, required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("directory", type=Path)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8092)
    serve.add_argument("--allow-network", action="append", default=[])
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.audit, args.data_dir, args.road_dir, args.output)
        return
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.review = Review(args.directory)
        server.authority = f"{args.host}:{args.port}"
        server.networks = [ip_network(network) for network in args.allow_network or ["127.0.0.0/8"]]
        server.serve_forever()


if __name__ == "__main__":
    main()
