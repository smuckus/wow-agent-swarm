"""Local search over possible target positions. Uses only client terrain and observations."""

import asyncio
import itertools
import json
import logging
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

from wowswarm.client import structures
from wowswarm.runtime.spatial import Hypotheses, Region

_LOG = logging.getLogger(__name__)
Point = tuple[float, float, float]
CELL = 25
SIGHT = 72
MAX_LEG = 145
MAX_SEARCHES = 32


def xyz(position) -> Point:
    return position["x"], position["y"], position["z"]


def cell(point: Point) -> str:
    # A floor in a building or cave can overlap a path above it.
    return ",".join(str(round(a / step)) for a, step in zip(point, (CELL, CELL, 10), strict=True))


@dataclass
class SearchState:
    origin: tuple[float, float]
    steps: int = 0
    target_kind: str = "any"
    misses: dict[str, int] = field(default_factory=dict)
    recent: list[str] = field(default_factory=list)
    sighting: Point | None = None
    hypotheses: Hypotheses | None = None
    blocked_views: list[Point] = field(default_factory=list)

    def blocked_here(self, here):
        return any(math.dist(p, here) < 35 for p in self.blocked_views)

    def search_region(self, region):
        if self.sighting and (not region or region.evidence != "minimap"):
            return Region(self.sighting[:2], "last sighting", 1, height=self.sighting[2])
        return region

    def eliminate(self, visible):
        # Evidence is soft. NPCs may move, despawn or be hidden by client rules.
        for key in {cell(p) for p in visible}:
            self.misses[key] = self.misses.get(key, 0) + 1
        if len(self.misses) > 4096:
            for key in list(self.misses)[:-4096]:
                del self.misses[key]


class Exploration:
    def __init__(self, player, path: Path | None = None):
        self.player = player
        self.path = path
        self.predictions = None
        self.sightings = {}
        self.states: dict[str, SearchState] = {}
        if path and path.exists():
            try:
                for key, row in json.loads(path.read_text()).items():
                    if row.get("hypotheses"):
                        row["hypotheses"] = Hypotheses.restore(row["hypotheses"])
                    state = SearchState(**row)
                    state.origin = tuple(state.origin)
                    if state.sighting is not None:
                        state.sighting = tuple(state.sighting)
                    self.states[key] = state
            except (OSError, TypeError, ValueError, AttributeError, KeyError):
                _LOG.warning("Cannot restore exploration history from %s", path, exc_info=True)

    def state(self, key, origin) -> SearchState:
        name = json.dumps(key)
        state = self.states.pop(name, None) or SearchState(tuple(origin))
        # Quest anchors and hypotheses are local. Share actual terrain coverage
        # across searches for the same name on the same map, including old saves.
        if key[1] != "survey":
            for other, previous in self.states.items():
                k = json.loads(other)
                if k[1] == "survey" or (k[0], k[2]) != (key[0], key[2]):
                    continue
                if previous.misses is not state.misses:
                    for tile, count in state.misses.items():
                        previous.misses[tile] = max(previous.misses.get(tile, 0), count)
                    state.misses = previous.misses
            seen = self.sightings.get(key[2])
            if seen:
                state.sighting = None
            if seen and seen.get("map_id") == key[0] and seen.get("position"):
                state.sighting = xyz(seen["position"])
        self.states[name] = state
        if len(self.states) > MAX_SEARCHES:
            del self.states[next(iter(self.states))]
        return state

    def save(self):
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            try:
                tmp.write_text(
                    json.dumps(
                        {
                            k: asdict(v)
                            | ({"sighting": None} if json.loads(k)[2] in self.sightings else {})
                            for k, v in self.states.items()
                        }
                    )
                )
                tmp.replace(self.path)
            except OSError:
                _LOG.warning("Cannot persist exploration history to %s", self.path, exc_info=True)

    async def _ground(self, here: Point) -> list[Point]:
        # Only sample the neighborhood needed for this leg and its sight radius.
        x, y, z = here
        grid = [
            (CELL * i, CELL * j)
            for i in range(round(x / CELL) - 8, round(x / CELL) + 9)
            for j in range(round(y / CELL) - 8, round(y / CELL) + 9)
            if math.hypot(CELL * i - x, CELL * j - y) <= MAX_LEG + SIGHT
        ]
        points = {}
        for batch in itertools.batched(grid, 8):
            projected = await asyncio.gather(
                *(self.player.project_walkable(a, b, z, search=(9, 9, 65)) for a, b in batch)
            )
            for p in projected:
                if p is not None:
                    points[cell(p)] = p
        return list(points.values())

    async def visible(self, view, points):
        near = [p for p in points if math.dist(view, p) <= SIGHT]
        if not near:
            return []
        clear = await self.player.terrain_visibility(view, near)
        return [p for p, seen in zip(near, clear, strict=True) if seen]

    async def _road_points(self, here, region):
        # Use only segments observed here, clipped to the current neighborhood.
        samples = []
        for segment in self.player.nearby_roads(125).get("segments", ()):
            for a, b in itertools.pairwise(segment["points"]):
                if min(math.dist(a, here[:2]), math.dist(b, here[:2])) > 125 + math.dist(a, b):
                    continue
                steps = max(1, math.ceil(math.dist(a, b) / 12))
                for i in range(steps + 1):
                    p = tuple(x + (y - x) * i / steps for x, y in zip(a, b, strict=True))
                    if 25 <= math.dist(here[:2], p) <= 125:
                        samples.append(p)
        selected = []
        for p in sorted(samples, key=region.distance):
            if all(math.dist(p, q) > 22 for q in selected):
                selected.append(p)
            if len(selected) >= 12:
                break
        projected = await asyncio.gather(
            *(self.player.project_walkable(*p, here[2], search=(6, 6, 50)) for p in selected)
        )
        return {p for p in projected if p is not None}

    async def _town_ground(self, center: Point, here: Point):
        # Probe at street elevation even if the character is on a ridge.
        # Select viewpoints from terrain alone. Never query for NPCs here.
        probes = [
            (center[0] + i * 15, center[1] + j * 15, center[2])
            for i in range(-8, 9)
            for j in range(-8, 9)
            if i * i + j * j <= 64
        ]

        async def sample(probe):
            p = await self.player.project_walkable(*probe, search=(7, 7, 15))
            if p is None or math.dist(p, here) > MAX_LEG + SIGHT:
                return None
            clear = await self.player.terrain_visibility(p, structures.sky_rays(p))
            return p, structures.cover(clear) == "covered"

        points = {}
        for batch in itertools.batched(probes, 8):
            for result in await asyncio.gather(*(sample(p) for p in batch)):
                if result:
                    points[result[0]] = result[1]
        return list(points), {p for p in points if points[p]}

    async def _transit_point(self, here, destination):
        # Use a short leg of the known route, even if the first bend takes
        # us away from the goal. The leg still has to pass score()'s checks.
        path = await self.player.walkable_route(destination)
        if not path or math.dist(path[-1], destination) > 6:
            return None
        remaining = MAX_LEG * 0.9
        for a, b in itertools.pairwise(path):
            length = math.dist(a, b)
            if length > remaining:
                return tuple(x + (y - x) * remaining / length for x, y in zip(a, b, strict=True))
            remaining -= length
        return path[-1]

    async def propose(
        self,
        snapshot,
        state: SearchState,
        direction: tuple[int, int] | None,
        region: Region | None = None,
        *,
        town: Point | None = None,
    ) -> tuple[Point, list[Point]] | None:
        here = xyz(snapshot["character"]["position"])
        covered = set()
        if town:
            points, covered = await self._town_ground(town, here)
        else:
            points = await self._ground(here)
        if not points:
            return None
        scanned = await self.visible(here, points)
        state.eliminate(scanned)
        region = state.search_region(region)
        transit = None
        distant_contact = (
            region is not None
            and region.evidence in ("last sighting", "player directions")
            and region.distance(here) > MAX_LEG
        )
        if distant_contact and region.height is not None:
            transit = await self._transit_point(here, (*region.center, region.height))
        road = set()
        if region and region.road:
            road = await self._road_points(here, region)

        def progress(p):
            if region:
                return region.distance(here) - region.distance(p)
            if direction:
                return sum((p[i] - here[i]) * direction[i] for i in range(2))
            return 0

        def potential(p):
            # Only shortlist by geometric progress or new visible ground.
            return (
                progress(p),
                sum(cell(q) not in state.misses for q in points if math.dist(p, q) <= SIGHT),
                -math.dist(here, p),
            )

        pool = [
            p
            for p in [*points, *sorted(road)]
            if 22 <= math.dist(here, p) <= MAX_LEG and cell(p) not in state.recent
        ]
        # A close, named dot can be on the other side of a wall in the
        # current grid cell. Test its estimated point with the same route,
        # exposure and outcome checks as the other candidate viewpoints.
        marker = None
        if region and (
            region.evidence == "minimap"
            or (
                region.evidence in ("last sighting", "player directions")
                and region.distance(here) <= MAX_LEG
            )
        ):
            height = region.height if region.height is not None else here[2]
            known = (*region.center, height)
            point = (
                known
                if known in points
                else await self.player.project_walkable(*known, search=(6, 6, 6))
            )
            if point and 1 <= math.dist(here, point) <= MAX_LEG:
                marker = point
                if point not in points:
                    points.append(point)
        if transit and cell(transit) not in state.recent:
            marker = transit
        shortlist = [marker] if marker else []
        ranked = sorted(pool, key=potential, reverse=True)
        for p in ranked:
            if all(math.dist(p, q) > (18 if town else 37) for q in shortlist):
                shortlist.append(p)
            if len(shortlist) >= 16:
                break

        # Coverage per distance is the search objective. Contact and survival
        # costs are predicted from the candidate paths below.
        async def score(p):
            path = await self.player.walkable_route(p, max_yards=MAX_LEG)
            if not path or math.dist(path[-1], p) > 6:
                return None
            visible = await self.visible(path[-1], points)
            length = sum(math.dist(a, b) for a, b in itertools.pairwise(path))
            new = sum(cell(q) not in state.misses for q in visible)
            coverage = new / max(1, len(visible))
            if region or direction:
                # A navmesh bend can make progress without reducing straight-line distance.
                value = length if p == transit else progress(p)
            else:
                value = new / max(length, 1)
            return value, p, path, coverage

        scores = []
        for batch in itertools.batched(shortlist, 4):
            scores.extend(s for s in await asyncio.gather(*(score(p) for p in batch)) if s)
        if not scores:
            # A ridge can separate every top-ranked viewpoint from the player.
            # Check the remaining local candidates in order before giving up.
            remaining = (p for p in ranked if p not in shortlist)
            for batch in itertools.batched(remaining, 4):
                scores.extend(s for s in await asyncio.gather(*(score(p) for p in batch)) if s)
                if scores:
                    break
        if not scores:
            return None
        scores.sort(key=lambda row: row[:2], reverse=True)
        top, dest, _, _ = scores[0]
        if self.predictions and len(scores) > 1:
            fresh = self.player.snapshot(radius=None)
            char = fresh.get("character") or {}
            if (
                char.get("map_id") != snapshot["character"]["map_id"]
                or not char.get("position")
                or not char.get("alive")
                or char.get("in_combat")
                or math.dist(xyz(char["position"]), here) > 5
            ):
                return None
            search_features = {
                p: dict(
                    search_advance=progress(p),
                    known_contact=int(state.sighting is not None),
                    road_view=int(p in road),
                    covered_view=int(p in covered),
                    prior_scans=state.misses.get(cell(p), 0),
                )
                for _, p, _, _ in scores
            }
            dest = self.predictions.routes(
                "search",
                fresh,
                [
                    (
                        p,
                        path,
                        value / max(1, abs(top)) if region or direction else coverage,
                        coverage,
                    )
                    for value, p, path, coverage in scores
                ],
                search_features=search_features,
            )
        return dest, points

    async def finish(self, state, destination, points, samples, *, blocked=False):
        # Only the actual path supplies evidence. A planned route is not an observation.
        observed = []
        for sample in samples:
            observed.extend(await self.visible(sample, points))
        new_ground = any(cell(p) not in state.misses for p in observed)
        state.eliminate(observed)
        if state.hypotheses:
            state.hypotheses.update(set(observed), blocked)
        if not blocked:
            state.recent = [*state.recent[-11:], cell(destination)]
        state.steps += 1
        self.save()
        return new_ground
