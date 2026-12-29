"""Traversal vocabulary for the adviser and reachable options for the CPU planner."""

import asyncio
import math

from wowswarm.navigation import NavigationError

from .quest_skills import (
    EXPLORATION_GROUND_SEARCH,
    EXPLORATION_HEADINGS,
    EXPLORATION_MAX_PATH_YARDS,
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


async def reachable_bearings(player, position):
    """Only propose moves whose projected destination has a complete, bounded route."""

    async def probe(heading, yards):
        try:
            end = scout_endpoint(position, heading, yards)
            ground = await player.project_walkable(*end, search=EXPLORATION_GROUND_SEARCH)
            if (
                ground
                and math.dist(ground, position) >= 1
                and await player.can_route_to(ground, max_yards=EXPLORATION_MAX_PATH_YARDS)
            ):
                return dict(heading=heading, yards=yards)
        except NavigationError:
            return None

    for yards in (30, 12):
        candidates = await asyncio.gather(*(probe(h, yards) for h in EXPLORATION_HEADINGS))
        reachable = [args for args in candidates if args]
        if reachable:
            return reachable
    return []
