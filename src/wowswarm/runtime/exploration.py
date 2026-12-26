"""Local search over possible target positions. Uses only client terrain and observations."""

import asyncio
import itertools
import json
import logging
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

from wowswarm.runtime.route_risk import RouteRisk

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
    misses: dict[str, int] = field(default_factory=dict)
    recent: list[str] = field(default_factory=list)
    sighting: Point | None = None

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

    def eliminate(self, visible):
        # Evidence is soft. NPCs may move, despawn or be hidden by client rules.
        for key in {cell(p) for p in visible}:
            self.misses[key] = min(3, self.misses.get(key, 0) + 1)
        if len(self.misses) > 4096:
            self.misses = dict(list(self.misses.items())[-4096:])


class Exploration:
    def __init__(self, player, path: Path | None = None, risk=None):
        self.player = player
        self.path = path
        self.risk = risk or RouteRisk()
        self.states: dict[str, SearchState] = {}
        if path and path.exists():
            try:
                for key, row in json.loads(path.read_text()).items():
                    state = SearchState(**row)
                    state.origin = tuple(state.origin)
                    if state.sighting is not None:
                        state.sighting = tuple(state.sighting)
                    self.states[key] = state
            except (OSError, TypeError, ValueError, AttributeError):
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

    async def propose(
        self, snapshot, state: SearchState, direction: tuple[int, int] | None
    ) -> tuple[Point, list[Point]] | None:
        here = xyz(snapshot["character"]["position"])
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
        weights = {p: state.weight(p, direction) for p in points}

        def potential(p):
            return sum(w for q, w in weights.items() if math.dist(p, q) <= SIGHT) / (
                60 + math.dist(here, p)
            )

        # Diversify before making expensive path queries. Never exclude a whole
        # neighborhood merely because the player once walked through it.
        pool = [
            p for p in points if 22 <= math.dist(here, p) <= MAX_LEG and cell(p) not in state.recent
        ]
        shortlist = []
        ranked = sorted(pool, key=potential, reverse=True)
        for p in ranked:
            if all(math.dist(p, q) > 37 for q in shortlist):
                shortlist.append(p)
            if len(shortlist) >= 16:
                break

        # Compare expected visible mass per unit of cost. The fixed cost and
        # extra-pull penalty use equivalent yards to discourage tiny or risky legs.
        async def score(p):
            path = await self.player.walkable_route(p, max_yards=MAX_LEG)
            if not path or math.dist(path[-1], p) > 6:
                return None
            visible = await self.visible(path[-1], points)
            length = sum(math.dist(a, b) for a, b in itertools.pairwise(path))
            danger = self.risk.estimate(snapshot, path)["extra_pull"]
            gain = sum(weights[q] for q in visible)
            return gain / (60 + length + 180 * danger), p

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
        _, dest = max(scores)
        return dest, points

    async def finish(self, state, destination, points, samples):
        # Only the actual path supplies evidence. A planned route is not an observation.
        observed = []
        for sample in samples:
            observed.extend(await self.visible(sample, points))
        state.eliminate(observed)
        state.recent = [*state.recent[-11:], cell(destination)]
        state.steps += 1
        self.save()
