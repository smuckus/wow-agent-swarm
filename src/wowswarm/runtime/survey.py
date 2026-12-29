"""Optional one-leg surveys near clusters of personally observed services."""

import math
from collections import Counter

from wowswarm.client.client import guard_route
from wowswarm.client.objects import (
    UNIT_NPC_FLAG_AUCTIONEER,
    UNIT_NPC_FLAG_FLIGHTMASTER,
    UNIT_NPC_FLAG_INNKEEPER,
    UNIT_NPC_FLAG_REPAIR,
    UNIT_NPC_FLAG_TRAINER,
    UNIT_NPC_FLAG_VENDOR,
)
from wowswarm.navigation import NavigationError
from wowswarm.runtime.exploration import MAX_LEG, xyz
from wowswarm.runtime.replay_protocol import SkillResult

SPEC = {
    "description": "Learn local services at one new viewpoint, including interiors.",
    "input_schema": {},
    "tags": ("navigation", "exploration"),
    "expected_effects": ("check new ground near known services or observe a new service",),
}
ROLES = {
    UNIT_NPC_FLAG_VENDOR: "vendor",
    UNIT_NPC_FLAG_REPAIR: "repair",
    UNIT_NPC_FLAG_TRAINER: "trainer",
    UNIT_NPC_FLAG_AUCTIONEER: "auctioneer",
    UNIT_NPC_FLAG_FLIGHTMASTER: "flight",
    UNIT_NPC_FLAG_INNKEEPER: "inn",
}
BUDGET = 8


def contacts(sightings, map_id):
    for name, row in sightings.items():
        if row.get("map_id") != map_id or not row.get("position"):
            continue
        flags = row.get("npc_flags") or 0
        roles = [role for bit, role in ROLES.items() if flags & bit]
        if roles:
            yield name, xyz(row["position"]), roles


class TownSurvey:
    def __init__(self, engine, sightings):
        self.engine = engine
        self.sightings = sightings

    def site(self, snapshot):
        char = snapshot.get("character") or {}
        if (
            not char.get("alive")
            or not char.get("position")
            or char.get("in_combat")
            or snapshot.get("transport")
        ):
            return None
        here = xyz(char["position"])
        # Group by contact, not by zone name. A zone can have several towns.
        groups = []
        for name, point, roles in sorted(
            contacts(self.sightings, char["map_id"]),
            key=lambda row: ("vendor" not in row[2], row[0]),
        ):
            found = next((g for g in groups if math.dist(g[1], point) < 120), None)
            if found is None:
                found = (name, point, Counter(), set())
                groups.append(found)
            found[2].update(roles)
            found[3].add(name)
        nearby = [g for g in groups if len(g[3]) >= 2 or g[2]["vendor"]]
        if not nearby:
            return None
        name, center, roles, known = min(nearby, key=lambda g: math.dist(g[1], here))
        state = self.engine.state((char["map_id"], "survey", name), center[:2])
        return name, center, roles, known, state, round(math.dist(center, here))

    def available(self, snapshot):
        site = self.site(snapshot)
        return bool(
            site
            and site[-1] <= MAX_LEG
            and site[-2].steps < BUDGET
            and not site[-2].blocked_here(xyz(snapshot["character"]["position"]))
        )

    def context(self, snapshot, services):
        site = self.site(snapshot)
        if not site:
            return
        name, _, roles, _, state, distance = site
        if distance > MAX_LEG and not any(
            "search_for" in info for info in services.values() if isinstance(info, dict)
        ):
            return
        info = dict(
            near=name,
            yards=distance,
            observed=dict(roles),
            legs_checked=state.steps,
            evidence="single merchant" if len(site[3]) == 1 else "service cluster",
        )
        if state.steps >= BUDGET:
            info["status"] = "Local survey budget used. Try another settlement if needed."
        elif state.blocked_here(xyz(snapshot["character"]["position"])):
            info["status"] = "No new reachable viewpoint here. Approach from a different location."
        elif distance > MAX_LEG:
            info["approach"] = dict(action="approach_known_target", target=name)
            info["purpose"] = "Return here to survey unexplored interiors for services."
        else:
            info["action"] = "survey_services"
            info["purpose"] = "Check buildings and covered passages outdoor searches can miss."
        services["settlement"] = info

    async def run(self, ctx):
        snapshot = ctx.snapshot(radius=None)
        site = self.site(snapshot)
        if not site or site[-1] > MAX_LEG:
            return SkillResult(
                "needs_replan", "Approach a known vendor or group of services first."
            )
        name, center, _, known, state, _ = site
        if state.steps >= BUDGET:
            return SkillResult("needs_replan", "Local survey budget used. Try another settlement.")
        start = snapshot["character"]
        samples = [xyz(start["position"])]
        if state.blocked_here(samples[0]):
            return SkillResult("needs_replan", "Change location before surveying again.")
        found = set()

        def inspect(_route):
            current = ctx.snapshot(radius=None)
            char = current.get("character") or {}
            if (
                char.get("map_id") != start["map_id"]
                or not char.get("alive")
                or not char.get("position")
                or char.get("in_combat")
                or current.get("transport")
            ):
                return "Survey interrupted by danger or transit."
            p = xyz(char["position"])
            if math.dist(samples[-1], p) >= 12:
                samples.append(p)
            for unit in current["nearby"]:
                label = unit.get("name")
                if (
                    not label
                    or label.casefold() in known
                    or not unit.get("alive")
                    or not unit.get("interactable", True)
                ):
                    continue
                for bit, role in ROLES.items():
                    if (unit.get("npc_flags") or 0) & bit:
                        found.add(f"{label} ({role})")
            return "Service spotted" if found else None

        try:
            proposal = await self.engine.propose(snapshot, state, None, town=center)
            if not proposal:
                if not inspect(None) and len(samples) == 1:
                    state.blocked_views = [*state.blocked_views[-7:], samples[0]]
                    self.engine.save()
                return SkillResult("needs_replan", "No reachable survey viewpoint here.")
            destination, points = proposal
            stopped = inspect(None)
            if not stopped and len(samples) == 1:
                with guard_route(inspect):
                    move = await ctx.action("move_to", *destination, max_yards=MAX_LEG)
                stopped = inspect(None)
                if not stopped or found:
                    samples.append(xyz(ctx.snapshot()["character"]["position"]))
                    await self.engine.finish(
                        state,
                        destination,
                        points,
                        samples,
                        blocked=not found and move["result"] != "arrived",
                    )
                if not stopped and move["result"] != "arrived":
                    return SkillResult("needs_replan", move.get("reason") or move["result"])
            if found:
                return SkillResult("done", "Observed " + ", ".join(sorted(found)[:5]))
            if stopped or len(samples) == 1:
                return SkillResult("needs_replan", stopped or "Moved during survey planning.")
            return SkillResult("done", f"Checked a viewpoint near {name}. No new services seen.")
        except NavigationError as exc:
            return SkillResult("needs_replan", str(exc))
