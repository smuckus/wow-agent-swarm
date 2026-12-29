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

    def weight(self, p: Point, direction: tuple[int, int] | None) -> float:
        """Unnormalized spatial prior times the likelihood of preceding negative scans."""
        dx = p[0] - self.origin[0]
        dy = p[1] - self.origin[1]
        distance = math.hypot(dx, dy)
        # Gradually broaden the prior, retaining a preference for the clue's neighborhood.
        width = min(450, 120 + 12 * self.steps)
        prior = math.exp(-distance / width)
        if direction and distance:
            cosine = (dx * direction[0] + dy * direction[1]) / (distance * math.hypot(*direction))
            prior *= 0.04 + max(0, cosine) ** 4
        if self.sighting:
            prior += 20 * math.exp(-math.dist(p, self.sighting) / 28)
        return prior * (0.08 ** self.misses.get(cell(p), 0))

    def search_region(self, region):
        if self.sighting and (not region or region.evidence != "minimap"):
            return Region(self.sighting[:2], "last sighting", 1, height=self.sighting[2])
        return region

    def eliminate(self, visible):
        # Evidence is soft. NPCs may move, despawn or be hidden by client rules.
        for key in {cell(p) for p in visible}:
            self.misses[key] = min(3, self.misses.get(key, 0) + 1)
        if len(self.misses) > 4096:
            self.misses = dict(list(self.misses.items())[-4096:])


class Exploration:
    def __init__(self, player, path: Path | None = None):
        self.player = player
        self.path = path
        self.predictions = None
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
        self.states[name] = state
        if len(self.states) > MAX_SEARCHES:
            del self.states[next(iter(self.states))]
        return state

    def save(self):
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps({k: asdict(v) for k, v in self.states.items()}))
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
        if (
            state.sighting
            and math.dist(here, state.sighting) < SIGHT
            and await self.visible(here, [state.sighting])
        ):
            state.sighting = None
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
        if region and region.evidence != "last sighting":
            width = 35 if region.evidence == "minimap" else (300 if road else 135)
            weights = {
                p: math.exp(-region.distance(p) / width) * 0.08 ** state.misses.get(cell(p), 0)
                for p in points
            }
        else:
            weights = {p: state.weight(p, direction) for p in points}

        if town:
            # Discover small interiors even when open ground sees more total cells.
            for p in covered:
                weights[p] *= 10

        def preference(p):
            if town and p in covered and cell(p) not in state.misses:
                return 4
            if not region:
                return 1
            # The macro objective matters during transit. Within a region,
            # return to maximizing actual visibility per yard.
            advance = region.distance(here) - region.distance(p)
            return math.exp(advance / (35 if region.evidence == "minimap" else 90)) * (
                12 if p in road else 1
            )

        def potential(p):
            return (
                preference(p)
                * sum(w for q, w in weights.items() if math.dist(p, q) <= SIGHT)
                / (60 + math.dist(here, p))
            )

        # Diversify before making expensive path queries. Never exclude a whole
        # neighborhood merely because the player once walked through it.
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
            or (region.evidence == "player directions" and region.distance(here) <= MAX_LEG)
        ):
            height = region.height if region.height is not None else here[2]
            point = await self.player.project_walkable(*region.center, height, search=(6, 6, 6))
            if point and 1 <= math.dist(here, point) <= MAX_LEG:
                marker = point
                weights[point] = 1.0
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
            gain = sum(weights[q] for q in visible)
            coverage = sum(cell(q) not in state.misses for q in visible) / max(1, len(visible))
            value = preference(p) * gain / (60 + length)
            if distant_contact:
                # During transit, crossing previously checked ground is useful.
                # Bound the local scan bonus so it cannot overwhelm route progress.
                advance = (region.distance(here) - region.distance(p)) / MAX_LEG
                value = (1 if p == transit else max(0, advance)) + 0.1 * coverage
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
            dest = self.predictions.routes(
                "search",
                fresh,
                [
                    (p, path, value / max(1e-12, top), coverage)
                    for value, p, path, coverage in scores
                ],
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
        state.recent = [*state.recent[-11:], cell(destination)]
        state.steps += 1
        self.save()
        return new_ground
