"""Traversal vocabulary for the adviser and reachable options for the CPU planner."""

import asyncio
import math
from dataclasses import replace

from wowswarm.navigation import NavigationError
from wowswarm.runtime.prediction import position, target_unit
from wowswarm.runtime.route_risk import hostiles
from wowswarm.runtime.spatial import dot_location

from .quest_skills import (
    EXPLORATION_GROUND_SEARCH,
    EXPLORATION_HEADINGS,
    EXPLORATION_MAX_PATH_YARDS,
    combat_target,
    scout_endpoint,
)

TRAVERSAL = {
    "approach_known_target": "Approach a visible target, marker or saved position.",
    "travel_to_known_place": "Travel to an exact destination in known_travel_destinations.",
    "follow_road_segment": "Follow a nearby road segment. Stop at a junction by default.",
    "move_by_bearing": "Move once by a bearing and distance in yards. No search.",
    "search_nearby": "Look nearby for a name and approach it if seen.",
    "explore_for": (
        "Find a named area, living unit, attackable creature, object, corpse, loot or service. "
        "Choose target_kind=corpse for remains even without loot, lootable to collect loot. "
        "Use scope objective for persistent exploration at the end of a plan or "
        "one_viewpoint for one scan. A quest heading is relative to its giver. "
        "The planner selects reachable viewpoints using saved coverage."
    ),
    "survey_services": "Check a viewpoint for new services in a known settlement.",
    "walk_out_of_obstacle": "Try a local walkable exit on foot.",
    "request_unstuck": "Request server relocation subject to eligibility and cooldown.",
}


def adviser_specs(specs):
    public = {}
    for name, spec in specs.items():
        if name not in TRAVERSAL:
            public[name] = spec
            continue
        if name == "explore_for" and "target_kind" not in spec["input_schema"]:
            public[name] = spec
            continue
        description = TRAVERSAL[name]
        fields = spec["input_schema"].copy()
        if name == "explore_for":
            fields.pop("from_origin", None)
            fields["scope"] = dict(
                type="string", enum=["objective", "one_viewpoint"], required=True
            )
            fields["target_kind"] = dict(fields["target_kind"], required=True)
        public[name] = dict(spec, description=description, input_schema=fields)
    return public


def traversal_guide(specs):
    return {name: specs[name]["description"] for name in TRAVERSAL if name in specs}


async def reachable_bearings(player, position, *, paths=None):
    """Only propose moves whose projected destination has a complete, bounded route."""

    async def probe(heading, yards):
        try:
            end = scout_endpoint(position, heading, yards)
            ground = await player.project_walkable(*end, search=EXPLORATION_GROUND_SEARCH)
            if not ground or math.dist(ground, position) < 1:
                return None
            route = await player.walkable_route(ground, max_yards=EXPLORATION_MAX_PATH_YARDS)
            if route:
                if paths is not None:
                    paths[end, EXPLORATION_GROUND_SEARCH] = route
                return dict(heading=heading, yards=yards)
        except NavigationError:
            return None

    reachable = []
    for yards in (30, 12):
        candidates = await asyncio.gather(*(probe(h, yards) for h in EXPLORATION_HEADINGS))
        reachable.extend(args for args in candidates if args)
    return reachable


def _destination(state, op, here, sightings):
    """Ground the first movement leg only, never resolve a stale GUID by name."""
    args = op.inputs
    if op.skill == "move_by_bearing":
        return scout_endpoint(here, args["heading"], args["yards"]), EXPLORATION_GROUND_SEARCH, None
    if op.skill == "travel_to_known_place":
        graph = state.get("travel", {})
        places = [
            *graph.get("places", ()),
            *(c.get("destination") or {} for c in graph.get("connections", ())),
        ]
        points = [
            position(place)
            for place in places
            if place.get("map_id") == state["character"]["map_id"]
            and place.get("name") == args["destination"]
            and place.get("position")
        ]
        if points:
            return min(points, key=lambda point: math.dist(here, point)), None, None
    if op.skill == "follow_road_segment":
        # Price the visible portion of the road. Stop at the segment boundary.
        roads = state.get("roads", {})
        segment = (roads.get("nearest") or {}).get("segment")
        row = next((s for s in roads.get("segments", ()) if s["id"] == segment), None)
        if row:
            heading = math.radians(EXPLORATION_HEADINGS[args["heading"]])
            forward = (
                max(
                    ("end", "start"), key=lambda side: math.cos(row["bearing_to_" + side] - heading)
                )
                == "end"
            )
            offset = max(0, row["along"] + (args["yards"] if forward else -args["yards"]))
            point = row["points"][-1]
            for a, b in zip(row["points"], row["points"][1:], strict=False):
                length = math.dist(a, b)
                if length and length >= offset:
                    point = [x + (y - x) * offset / length for x, y in zip(a, b, strict=True)]
                    break
                offset -= length
            return (*point, here[2]), EXPLORATION_GROUND_SEARCH, None
    if op.skill not in {
        "fight",
        "engage",
        "loot",
        "talk",
        "approach_known_target",
        "repair",
        "sell",
        "open_trainer",
        "open_vendor",
        "gather",
        "interact",
    }:
        return None
    target = args.get("target")
    if not isinstance(target, str):
        return None
    combat = op.skill in ("fight", "engage")
    unit = combat_target(state, target) if combat else target_unit(state, target)
    if unit:
        if unit.get("distance", math.inf) <= 4 or not unit.get("position"):
            return None
        return position(unit), None, unit["guid"] if combat else None
    if op.skill == "approach_known_target" and not target.lower().startswith("0x"):
        name = target.casefold()
        row = sightings.get(name)
        if row and row.get("map_id") == state["character"]["map_id"] and row.get("position"):
            return position(row), None, None
        if dot := dot_location(state, name):
            return dot, (6, 6, 6), None


class CandidatePaths:
    """One bounded batch per decision. Rebind targets after navigation I/O."""

    def __init__(self):
        self.pending = {}
        self.ready = None
        self.origin = None

    async def preview(self, player):
        async def path(key):
            point, search = key
            try:
                async with asyncio.timeout(1):
                    if search:
                        point = await player.project_walkable(*point, search=search)
                    return key, await player.walkable_route(point) if point else None
            except (NavigationError, TimeoutError):
                return None  # No evidence of a blocked route.

        requests, self.pending = self.pending, {}
        paths = await asyncio.gather(*(path(k) for k in requests))
        self.ready = dict(result for result in paths if result is not None)

    def compare(self, state, plans, sightings, here, assess, known_paths, recent=()):
        origin = (state["character"].get("map_id"), here)
        paths, self.ready = self.ready if self.origin == origin else None, None
        self.origin = origin
        observations = {}
        if not plans or not here or not assess or state["character"].get("in_combat"):
            return plans, observations
        # Even a neutral target can require an impossible walk. Retry the path
        # query before repeating the same failed action from this position.
        failed = [
            r
            for r in recent[-18:]
            if r.get("no_path") and r.get("position") == [round(here[0]), round(here[1])]
        ]
        if not failed and not hostiles(state):
            return plans, observations

        candidates = []
        for plan in plans:
            action = plan.steps[0]
            leg = _destination(state, action, here, sightings)
            if not leg:
                continue
            point, search, intended = leg
            key = point, search
            path = known_paths.get(key)
            if paths is None and not path and len(self.pending) < 8:
                self.pending[key] = None
            candidates.append((plan, key, path, intended))
        if self.pending:
            return [], observations
        costs = {}
        unreachable = set()
        for plan, key, path, intended in candidates:
            action = plan.steps[0]
            route = path or (paths or {}).get(key)
            # A timeout, moving target or omitted preview is inconclusive.
            # A missing complete route alone cannot rule out ranged interaction.
            if (
                not path
                and paths
                and key in paths
                and paths[key] is None
                and any(r["action"] == action.skill and r["args"] == action.inputs for r in failed)
            ):
                unreachable.add(id(action))
                continue
            # The destination may have moved during the preview, or only
            # partial navigation may be available. Mark straight-line estimates.
            points = [here, *route[1:]] if route else [here, key[0]]
            risk = assess(state, action.skill, points, intended)
            info = dict(
                path="navmesh" if route else "direct_estimate",
                incidental=risk["threats"],
                cost=round(risk["cost"], 4),
            )
            observations[id(action)] = info
            costs[id(action)] = risk["cost"]
        adjusted = [
            replace(p, score=p.score - costs.get(id(p.steps[0]), 0))
            for p in plans
            if id(p.steps[0]) not in unreachable
        ]
        return sorted(adjusted, key=lambda p: p.score, reverse=True), observations
