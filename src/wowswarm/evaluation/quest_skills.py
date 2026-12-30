"""Player-equivalent local mechanics for the single-agent quest benchmark."""

import asyncio
import math
from collections import Counter, deque

from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.item_context import HEARTHSTONE_ITEM
from wowswarm.client.items import EQUIPMENT_SLOT_NAMES
from wowswarm.client.perception import loot_target, slot_blocker
from wowswarm.navigation import NavigationError
from wowswarm.reference.matching import numeric_reference, ranked_name_matches
from wowswarm.roads import DEFAULT_ROAD_SNAP
from wowswarm.runtime import SkillResult
from wowswarm.runtime.context import learned_directions
from wowswarm.runtime.exposure import rest_interruption
from wowswarm.runtime.replay_protocol import WAITING_FOR_REWARD
from wowswarm.runtime.services import search_contact as search_target
from wowswarm.runtime.spatial import (
    EXPLORATION_HEADINGS,
    HEADINGS,
    dot_location,
    in_area,
    scout_endpoint,
)

RADIUS = 130.0
PARTIAL_APPROACH = "Path ended short of the target and sight was lost."
BASIC_MELEE_SPELL = 6603
RETREAT_YARDS = 45.0
RETREAT_PREVIEWS = 8
SCOUT_OFF_MESH = "no navigation mesh near that scout point"
EXPLORATION_GROUND_SEARCH = (4.0, 4.0, 10.0)
EXPLORATION_MAX_PATH_YARDS = 150.0
WEAPON_SLOTS = ("main_hand", "off_hand", "ranged")
ROAD_FOLLOW_SKILL = {
    "description": "Stay on a nearby road and follow it in the direction of travel.",
    "input_schema": {
        "heading": {"type": "string", "required": True, "enum": list(HEADINGS)},
        "yards": {"type": "integer", "required": True, "minimum": 20, "maximum": 150},
        "stop_at_junction": {
            "type": "boolean",
            "description": "Stop to choose a branch (defaults to true). False continues ahead.",
        },
    },
    "expected_effects": ("character traverses part of the visible road",),
    "tags": ("movement", "explore"),
}
SLOT_REFERENCE = {
    "type": ["integer", "string"],
    "enum": [*range(len(EQUIPMENT_SLOT_NAMES)), *EQUIPMENT_SLOT_NAMES],
}
NAME_OR_ID = {"type": ["integer", "string"], "minimum": 1, "minLength": 1}


def coordinates(position: dict) -> tuple[float, float, float]:
    return position["x"], position["y"], position["z"]


def matches(snapshot: dict, name: str) -> list[dict]:
    key = name.casefold()
    return sorted(
        (
            unit
            for unit in snapshot["nearby"]
            if key in ((unit.get("name") or "").casefold(), unit["guid"].casefold())
        ),
        key=lambda unit: unit.get("distance", float("inf")),
    )


def visible(snapshot: dict, name: str, *, alive: bool | None = None) -> dict | None:
    return next(
        (
            unit
            for unit in matches(snapshot, name)
            if alive is None or unit.get("alive", True) == alive
        ),
        None,
    )


def service_matches(units, target: str) -> list[dict]:
    units = list(units)
    key = target.strip().casefold()
    number = numeric_reference(key)
    exact = [
        unit
        for unit in units
        if unit["guid"].casefold() == key
        or (number is not None and int(unit["guid"], 16) == number)
    ]
    if exact or number is not None:
        return exact
    choices = ranked_name_matches(key, map(reference_names, units))
    return [units[index] for index in choices]


def service_options(units, allowed=lambda _: True) -> list[str]:
    units = list(units)
    names = Counter(" ".join(unit["name"].casefold().split()) for unit in units if unit.get("name"))
    return list(
        dict.fromkeys(
            unit["name"] if names[" ".join(unit["name"].casefold().split())] == 1 else unit["guid"]
            for unit in units
            if unit.get("name") and allowed(unit)
        )
    )


def reference_names(row: dict) -> tuple[str, ...]:
    name = row.get("name")
    if not name:
        return ()
    if rank := row.get("rank"):
        return name, f"{name} ({rank})"
    return (name,)


def observed_reference(rows, reference: int | str, *, key: str) -> dict | None:
    number = numeric_reference(reference)
    if number is not None:
        return next((row for row in rows if row[key] == number), None)
    if not isinstance(reference, str):
        return None
    rows = list(rows)
    candidates = ranked_name_matches(reference, map(reference_names, rows))
    return rows[candidates[0]] if len({rows[index][key] for index in candidates}) == 1 else None


def reference_options(rows, *, key: str) -> list[int | str]:
    ids = set()
    names: dict[str, tuple[str, set[int]]] = {}
    for row in rows:
        ident = row[key]
        ids.add(ident)
        for name in reference_names(row):
            names.setdefault(name.casefold(), (name, set()))[1].add(ident)
    return sorted(ids) + sorted(name for name, matching in names.values() if len(matching) == 1)


def carried_item(rows: list[dict], reference: int | str) -> dict | None:
    return observed_reference(rows, reference, key="entry")


def equipment_slot(value: str | int | None) -> int | None:
    if isinstance(value, str):
        return EQUIPMENT_SLOT_NAMES.index(value) if value in EQUIPMENT_SLOT_NAMES else None
    if type(value) is int and 0 <= value < len(EQUIPMENT_SLOT_NAMES):
        return value
    return None


def known_spell(rows: list[dict], reference: int | str | None) -> dict | None:
    number = numeric_reference(reference)
    if number is not None or not isinstance(reference, str):
        return next((row for row in rows if row["id"] == number), None)

    def priority(row):
        rank = (row.get("rank") or "").rsplit(maxsplit=1)
        return bool(row.get("ready")), int(rank[-1]) if rank and rank[-1].isdigit() else 0

    matching = [rows[index] for index in ranked_name_matches(reference, map(reference_names, rows))]
    if len({row["name"].casefold() for row in matching}) > 1:
        return None
    best = max(matching, key=priority, default=None)
    if best is None or sum(priority(row) == priority(best) for row in matching) > 1:
        return None
    return best


def is_loot_target(unit: dict) -> bool:
    return loot_target(unit)


def action_result(result: dict, expected: str) -> SkillResult:
    reason = result.get("reason") or result.get("kind") or result["result"]
    if reason == "gossip":
        reason = "conversation opened"
    return SkillResult("done" if result["result"] == expected else "needs_replan", reason)


def combat_target(snapshot: dict, name: str) -> dict | None:
    selector = name.strip().casefold()
    living = (
        unit
        for unit in snapshot["nearby"]
        if unit.get("type") in {"creature", "player"} and unit.get("alive")
    )
    if selector.startswith("0x"):
        return next((unit for unit in living if unit["guid"].casefold() == selector), None)
    return min(
        (unit for unit in living if (unit.get("name") or "").casefold() == selector),
        key=lambda unit: unit["distance"],
        default=None,
    )


def self_target(snapshot: dict, name: str | None) -> bool:
    if not name:
        return True
    character = snapshot.get("character") or {}
    selector = name.strip().casefold()
    return bool(selector) and selector in {
        "self",
        "$self",
        (character.get("name") or "").casefold(),
        (character.get("guid") or "").casefold(),
    }


def active_attackers(snapshot: dict) -> list[dict]:
    character = snapshot.get("character") or {}
    guid = character.get("guid")
    if guid is None:
        return []
    return [
        unit
        for unit in snapshot["nearby"]
        if unit.get("type") in {"creature", "player"}
        and unit.get("alive")
        and unit.get("target") == guid
        and (character.get("in_combat") or unit.get("in_combat"))
    ]


def retreat_points(position: dict, attackers: list[dict]) -> list[tuple[float, float, float]]:
    origins = [coordinates(unit["position"]) for unit in attackers if unit.get("position")]
    if not origins:
        return []
    x, y, z = coordinates(position)
    angles = list(map(math.radians, range(0, 360, 45)))

    def project(angle: float, distance: float) -> tuple[float, float, float]:
        return x + distance * math.cos(angle), y + distance * math.sin(angle), z

    angles.sort(
        key=lambda angle: (
            -min(math.dist(project(angle, RETREAT_YARDS), origin) for origin in origins)
        )
    )
    return [project(angle, distance) for angle in angles for distance in (RETREAT_YARDS, 20.0)]


class QuestSkills:
    def __init__(self, sightings: dict) -> None:
        self.sightings = sightings
        self.rank_retreat_points = None
        self.preview_retreat_routes = None
        self.predictions = None
        self._search_key: tuple[int, str, str | None, str] | None = None
        self._search_center: tuple[float, float, float] | None = None
        self._search_index = 0
        self._search_reached = 0
        self._search_attempted = 0
        self._search_failure = None
        self._search_history: deque[tuple[tuple[int, str], tuple[float, float, float]]] = deque(
            maxlen=64
        )

    @staticmethod
    async def _approach(ctx, unit: dict, distance: float = 4) -> SkillResult:
        guid = unit["guid"]
        alive = unit.get("alive")
        label = unit.get("name") or guid
        if unit.get("type") == "gameobject":
            label = f"the world object named {label}"
        for _ in range(3):
            if unit["distance"] <= distance:
                return SkillResult("done", f"within {distance:g} yards of {label}")
            if not unit.get("position"):
                return SkillResult("needs_replan", "target has no observed position")
            movement = await ctx.action("move_to", *coordinates(unit["position"]))
            if movement["result"] not in {"arrived", "partial"}:
                return action_result(movement, "arrived")
            unit = visible(ctx.snapshot(radius=RADIUS), guid, alive=alive)
            if unit is None and movement["result"] == "partial":
                return SkillResult("needs_replan", PARTIAL_APPROACH)
            if unit is None and movement["result"] == "arrived":
                # A sight sample taken on the final bend may still be active
                # at arrival. Allow a new frame, keeping the exact target.
                await asyncio.sleep(0.3)
                unit = visible(ctx.snapshot(radius=RADIUS), guid, alive=alive)
            if unit is None:
                return SkillResult("needs_replan", "target left observation range or changed state")
        if unit["distance"] <= distance:
            return SkillResult("done", f"within {distance:g} yards of {label}")
        return SkillResult("progress", f"target is still {unit['distance']:.1f} yards away")

    async def move_by_bearing(self, ctx) -> SkillResult:
        current = ctx.snapshot()["character"]
        candidate = scout_endpoint(
            coordinates(current["position"]), ctx.inputs["heading"], ctx.inputs["yards"]
        )
        try:
            ground = await ctx.action(
                "project_walkable", *candidate, search=EXPLORATION_GROUND_SEARCH
            )
        except NavigationError as exc:
            return SkillResult("needs_replan", str(exc))
        if ground is None:
            return SkillResult("needs_replan", SCOUT_OFF_MESH)
        result = await ctx.action("move_to", *ground, max_yards=EXPLORATION_MAX_PATH_YARDS)
        if result.get("stopped") == "step_limit":
            return SkillResult("progress", "Scout paused after a terrain detour.")
        return SkillResult(
            "done" if result["result"] == "arrived" else "needs_replan",
            result.get("reason") or result["result"],
        )

    async def approach_known_target(self, ctx) -> SkillResult:
        return await self._goto(ctx, ctx.inputs["target"])

    async def _goto(self, ctx, target: str) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        exact = target.casefold().startswith("0x")
        unit = visible(snapshot, target, alive=None if exact else True)
        if exact and unit is None:
            # Perception can drop a moving unit for one update. Recheck
            # the same GUID only, never substitute another by name.
            await asyncio.sleep(0.35)
            snapshot = ctx.snapshot(radius=RADIUS)
            unit = visible(snapshot, target)
        if unit:
            return await self._approach(ctx, unit)
        key = target.casefold()
        known = self.sightings.get(key)
        map_id = snapshot["character"]["map_id"]
        if not known or known["map_id"] != map_id:
            if dot := dot_location(snapshot, key):
                # Anchor projection to the estimated floor. A wide vertical
                # search can silently snap to another storey below the marker.
                position = snapshot["character"]["position"]
                try:
                    ground = await ctx.action("project_walkable", *dot, search=(6, 6, 6))
                except NavigationError as exc:
                    return SkillResult("needs_replan", str(exc))
                if not ground or math.dist(ground, coordinates(position)) < 1:
                    return SkillResult(
                        "needs_replan", "No closer walkable minimap point. Try another viewpoint."
                    )
                moved = await ctx.action("move_to", *ground, max_yards=EXPLORATION_MAX_PATH_YARDS)
                fresh = ctx.snapshot(radius=RADIUS)
                if unit := visible(fresh, target, alive=True):
                    return await self._approach(ctx, unit)
                if moved["result"] not in {"partial", "arrived"}:
                    return action_result(moved, "arrived")
                if moved["result"] == "partial" and moved.get("stopped") != "step_limit":
                    return SkillResult("needs_replan", "Only a partial path to the minimap dot.")
                if (
                    dot_location(fresh, key)
                    and math.dist(
                        coordinates(fresh["character"]["position"]), coordinates(position)
                    )
                    >= 1
                ):
                    return SkillResult(
                        "progress", f"Moved toward {target}'s minimap dot. No visual contact yet."
                    )
                return SkillResult(
                    "needs_replan", f"{target} was not visible at the estimated minimap point."
                )
            if any(
                pin.get("map_id") == map_id and (pin.get("name") or "").casefold() == key
                for pin in learned_directions(snapshot)
            ):
                result = await ctx.action("travel_to", target)
                if result["result"] == "arrived":
                    return SkillResult("done", f"Arrived at the learned map pin for {target}")
                return action_result(result, "arrived")
            return SkillResult("needs_replan", "target has no observed position on this map")
        moved = await ctx.action("move_to", *coordinates(known["position"]), max_yards=150.0)
        if moved["result"] == "partial":
            return SkillResult("progress", moved.get("reason") or f"moving toward {target}")
        if moved["result"] != "arrived":
            return action_result(moved, "arrived")
        if unit := visible(ctx.snapshot(radius=RADIUS), target, alive=True):
            return await self._approach(ctx, unit)
        return SkillResult(
            "needs_replan", f"{target} was not visible at its last observed position"
        )

    async def follow_road_segment(self, ctx):
        heading = math.radians(HEADINGS[ctx.inputs["heading"]])
        result = await ctx.action(
            "follow_road",
            heading,
            max_yards=ctx.inputs["yards"],
            stop_at_junction=ctx.inputs.get("stop_at_junction", True),
        )
        distance = result.get("road_distance", 0)
        stopped = result.get("stopped")
        if stopped in {"road_blocked", "loop"}:
            reason = (
                "the next stretch is not walkable"
                if stopped == "road_blocked"
                else ("the road would retrace an earlier segment")
            )
            return SkillResult(
                "needs_replan", f"Followed the road for {distance:g} yards; {reason}."
            )
        if result["result"] in {"arrived", "partial"} and distance > 0:
            reached = {
                "junction": " and reached a junction",
                "end_of_road": " and reached the end of the road",
            }.get(stopped, "")
            return SkillResult("done", f"followed the road for {distance:g} yards{reached}")
        if stopped == "end_of_road":
            return SkillResult(
                "needs_replan", "end_of_road. Check nearby landmarks or explore another direction."
            )
        if result.get("reason") == "no_nearby_road":
            return SkillResult(
                "needs_replan", "no_nearby_road. Scout toward the destination to find a road."
            )
        return SkillResult("needs_replan", result.get("reason") or "road movement made no progress")

    @staticmethod
    def _road_headings(snapshot):
        roads = snapshot.get("roads", {})
        road = roads.get("nearest")
        distance = roads.get("distance")
        if not road or distance is None or distance > DEFAULT_ROAD_SNAP:
            return []
        return list(
            dict.fromkeys(
                min(
                    HEADINGS,
                    key=lambda label: abs(
                        math.remainder(road[key] - math.radians(HEADINGS[label]), math.tau)
                    ),
                )
                for key in ("bearing_to_start", "bearing_to_end")
            )
        )

    async def search_nearby(self, ctx) -> SkillResult:
        target = ctx.inputs["target"]
        snapshot = ctx.snapshot(radius=RADIUS)
        character = snapshot["character"]
        if not character or not character["position"]:
            return SkillResult("needs_replan", "search origin is unavailable")
        kind = ctx.inputs.get("target_kind", "any")
        if kind in ("any", "area") and in_area(character, target):
            self._search_key = None
            return SkillResult("done", "Search area reached.")
        observed_names = {
            name: name
            for name, sighting in self.sightings.items()
            if sighting["map_id"] == character["map_id"]
        }
        observed_names.update(
            {
                unit["name"].casefold(): unit["name"]
                for unit in snapshot["nearby"]
                if unit.get("name")
            }
        )
        names = list(observed_names.values())
        candidates = ranked_name_matches(target, ((name,) for name in names))
        if len(candidates) == 1:
            target = names[candidates[0]]
        if unit := search_target(snapshot, target, kind):
            self._search_key = None
            return await self._approach(ctx, unit)
        heading = ctx.inputs.get("heading")
        key = (character["map_id"], target.casefold(), heading, kind)
        remembered = self.sightings.get(key[1])
        if (
            kind == "any"
            and heading is None
            and remembered is not None
            and remembered["map_id"] == key[0]
        ):
            self._search_key = None
            return await self._goto(ctx, target)
        if key != self._search_key:
            self._search_key = key
            self._search_center = coordinates(character["position"])
            self._search_index = self._search_reached = self._search_attempted = 0
            self._search_failure = None
        assert self._search_center is not None
        x, y, z = self._search_center
        if heading is None:
            waypoints = [(radius, angle) for radius in (40, 90) for angle in (0, -90, 180, 90)]
        else:
            center = EXPLORATION_HEADINGS[heading]
            waypoints = [(35, center), (65, center), (95, center)]
            waypoints.extend((95, center + angle) for angle in (-30, 30))
        probes = 0
        while self._search_index < len(waypoints) and probes < 3:
            radius, angle = waypoints[self._search_index]
            radians = math.radians(angle)
            elevation = (snapshot["character"].get("position") or {}).get("z", z)
            candidate = (x + radius * math.cos(radians), y + radius * math.sin(radians), elevation)
            area_key = key[:2]
            if any(
                area == area_key and math.dist(previous, candidate) <= 12
                for area, previous in self._search_history
            ):
                self._search_index += 1
                continue
            probes += 1
            try:
                ground = await ctx.action(
                    "project_walkable", *candidate, search=EXPLORATION_GROUND_SEARCH
                )
                if ground is None and heading is not None and self._search_index == 0:
                    for turn in (-45, 45):
                        bearing = math.radians(angle + turn)
                        around_bend = (
                            x + 25 * math.cos(bearing),
                            y + 25 * math.sin(bearing),
                            elevation,
                        )
                        ground = await ctx.action(
                            "project_walkable", *around_bend, search=EXPLORATION_GROUND_SEARCH
                        )
                        if ground is not None:
                            candidate = around_bend
                            break
            except NavigationError as exc:
                self._search_key = None
                return SkillResult("needs_replan", str(exc))
            if ground is None:
                self._search_index += 1
                self._search_history.append((area_key, candidate))
                self._search_failure = "no navigation mesh near a candidate"
                continue
            moved = await ctx.action("move_to", *ground, max_yards=EXPLORATION_MAX_PATH_YARDS)
            if moved["result"] == "interrupted":
                self._search_key = None
                return action_result(moved, "arrived")
            paused = moved.get("stopped") == "step_limit"
            if not paused:
                # Leave an unfinished probe pending if the runtime cancels this leg.
                self._search_index += 1
                self._search_history.append((area_key, candidate))
                self._search_attempted += 1
                if moved["result"] == "arrived":
                    self._search_reached += 1
                else:
                    self._search_failure = moved.get("reason") or moved["result"]
            snapshot = ctx.snapshot(radius=RADIUS)
            if (snapshot["character"] or {}).get("map_id") != key[0]:
                self._search_key = None
                return SkillResult("needs_replan", "map changed during search")
            if kind in ("any", "area") and in_area(snapshot["character"], ctx.inputs["target"]):
                self._search_key = None
                return SkillResult("done", "Search area reached.")
            if unit := search_target(snapshot, target, kind):
                self._search_key = None
                return await self._approach(ctx, unit)
            if paused:
                return SkillResult("progress", f"Paused search for {target} at movement limit.")

        reached = f"Reached {self._search_reached} of {self._search_attempted} walkable waypoints."
        if self._search_index == len(waypoints):
            self._search_key = None
            detail = f" Last obstacle was {self._search_failure}." if self._search_failure else ""
            if self._search_reached == 0:
                detail += " Scout from a different position or try a different heading."
            return SkillResult("needs_replan", f"{target} was not seen. {reached}{detail}")
        return SkillResult("progress", f"Searching for {target}. {reached}")

    async def travel_to_known_place(self, ctx) -> SkillResult:
        result = await ctx.action("travel_to", ctx.inputs["destination"])
        return action_result(result, "arrived")

    async def talk(self, ctx) -> SkillResult:
        unit = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"], alive=True)
        if unit is None:
            return SkillResult("needs_replan", "talk target is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        result = await ctx.action("talk_to", int(unit["guid"], 16))
        if result.get("kind") == "request_items" and result.get("completable") == "not_completable":
            return SkillResult("done", "dialog opened; server reports unmet quest requirements")
        return action_result(result, "opened")

    async def accept(self, ctx, *, quest=None) -> SkillResult:
        snapshot = ctx.snapshot()
        dialog = snapshot["dialog"]
        if not dialog:
            return SkillResult("needs_replan", "open the giver's quest dialog before accepting")
        return action_result(
            await ctx.action(
                "accept_quest", dialog["guid"], quest if quest is not None else ctx.inputs["quest"]
            ),
            "accepted",
        )

    async def read(self, ctx) -> SkillResult:
        return action_result(await ctx.action("quest_info", ctx.inputs["quest"]), "read")

    async def cast(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        spell = known_spell(snapshot["spellbook"], ctx.inputs["spell"])
        if spell is None:
            return SkillResult("needs_replan", "requested spell is unknown or ambiguous")
        if not spell.get("ready"):
            return SkillResult("needs_replan", "requested spell is not ready")
        guid = None
        name = ctx.inputs.get("target")
        if not self_target(snapshot, name):
            if spell.get("around_caster"):
                return SkillResult("needs_replan", "this spell affects nearby enemies; target self")
            target = combat_target(snapshot, name)
            if target is None:
                return SkillResult("needs_replan", "living spell target is not visible")
            guid = int(target["guid"], 16)
        result = await ctx.action("cast", spell["id"], guid)
        if result["result"] in {"started", "launched"}:
            return SkillResult("done", result["result"])
        return action_result(result, "launched")

    async def _rank_escape_routes(self, ctx, snapshot, options):
        # Keep diverse walkable alternatives, including routes through visible
        # packs. Exposure enters the model as a feature, never an eligibility test.
        candidates = list(dict.fromkeys(options))
        previews = await self.preview_retreat_routes(
            candidates[:RETREAT_PREVIEWS], max_yards=RETREAT_YARDS
        )
        snapshot = ctx.snapshot(radius=RADIUS)
        if not (snapshot.get("character") or {}).get("position"):
            return [], snapshot
        ordered = [p for p in candidates if previews.get(p)]
        if self.predictions and len(ordered) > 1:
            chosen = self.predictions.routes(
                "escape", snapshot, [(p, previews[p], 0, None) for p in ordered]
            )
            ordered.remove(chosen)
            ordered.insert(0, chosen)
        ordered.extend(p for p in candidates if p not in previews)
        return ordered, snapshot

    async def retreat(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        if not (snapshot.get("character") or {}).get("in_combat") and not active_attackers(
            snapshot
        ):
            return SkillResult("done", "out of combat")
        await ctx.action("stop_attack")
        for _ in range(4):
            character = snapshot.get("character") or {}
            if not character.get("alive"):
                return SkillResult("needs_replan", "character died while retreating")
            attackers = active_attackers(snapshot)
            if not character.get("in_combat") and not attackers:
                return SkillResult("done", "out of combat")
            before = character.get("position")
            if not before:
                break
            options = retreat_points(before, attackers)
            if self.rank_retreat_points:
                options = self.rank_retreat_points(snapshot, options)
            if self.preview_retreat_routes and options:
                options, snapshot = await self._rank_escape_routes(ctx, snapshot, options)
                character = snapshot.get("character") or {}
                if not character.get("alive"):
                    return SkillResult("needs_replan", "character died while retreating")
                if not character.get("in_combat") and not active_attackers(snapshot):
                    return SkillResult("done", "out of combat")
                before = character.get("position")
                if not before:
                    break
            for point in options[:8]:
                await ctx.action("move_to", *point, max_yards=RETREAT_YARDS)
                snapshot = ctx.snapshot(radius=RADIUS)
                character = snapshot.get("character") or {}
                if not character.get("alive"):
                    return SkillResult("needs_replan", "character died while retreating")
                if not character.get("in_combat") and not active_attackers(snapshot):
                    return SkillResult("done", "out of combat")
                after = character.get("position")
                if after and math.dist(coordinates(before), coordinates(after)) >= 1:
                    break
            else:
                break
        return SkillResult("needs_replan", "no observed retreat route cleared combat")

    @staticmethod
    async def _move_into_spell_range(ctx, character, target, standoff: float) -> SkillResult:
        if not (character.get("position") and target.get("position")):
            return SkillResult("needs_replan", "target has no observed position")
        origin = coordinates(character["position"])
        destination = coordinates(target["position"])
        length = math.dist(origin, destination)
        if length <= standoff:
            return SkillResult("needs_replan", "target distance changed during approach")
        fraction = 1 - standoff / length
        point = tuple(
            start + (end - start) * fraction for start, end in zip(origin, destination, strict=True)
        )
        result = await ctx.action("move_to", *point)
        if result["result"] in {"arrived", "partial"}:
            return SkillResult("done")
        return action_result(result, "arrived")

    async def fight(self, ctx, *, abilities=None) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        target = combat_target(snapshot, ctx.inputs["target"])
        if target is None:
            attackers = [unit.get("name") or unit["guid"] for unit in active_attackers(snapshot)]
            reason = "living fight target is not visible"
            if attackers:
                reason += "; active attackers: " + ", ".join(dict.fromkeys(attackers[:6]))
            return SkillResult("needs_replan", reason)
        if blocker := combat_target_blocker(target):
            return SkillResult(
                "needs_replan", f"{target.get('name') or target['guid']} is {blocker}."
            )
        target_guid = target["guid"]
        if abilities is not None:
            return await abilities.fight(ctx, target_guid, self._approach)
        guid = int(target_guid, 16)
        spellbook = snapshot["spellbook"]
        spell_reference = ctx.inputs.get("spell")
        attack = known_spell(spellbook, spell_reference)
        basic_melee = (
            numeric_reference(spell_reference) == BASIC_MELEE_SPELL
            or (isinstance(spell_reference, str) and spell_reference.strip().casefold() == "attack")
            or (attack is not None and attack["id"] == BASIC_MELEE_SPELL)
        )
        heal = known_spell(spellbook, ctx.inputs.get("heal"))
        for key, spell in (("spell", attack), ("heal", heal)):
            if key == "spell" and basic_melee:
                continue
            if key in ctx.inputs and (spell is None or spell.get("passive")):
                return SkillResult("needs_replan", f"{key} must identify a known active spell")
        attack_spell = attack["id"] if attack and not basic_melee else None
        heal_spell = heal["id"] if heal else None
        ranged = next(
            (
                entry
                for entry in spellbook
                if not basic_melee
                and entry.get("ready")
                and not entry.get("around_caster")
                and entry.get("max_range_yards", 0) > 8
                and (
                    entry["id"] == attack_spell
                    if attack_spell is not None
                    else entry.get("direct_damage")
                )
                and target["distance"] >= entry["min_range_yards"]
            ),
            None,
        )
        standoff = None
        minimum = 0.0
        if ranged is not None:
            attack_spell = ranged["id"]
            minimum = ranged["min_range_yards"]
            standoff = max(minimum + 0.5, ranged["max_range_yards"] - 4.0)
        range_retry = False
        melee_started = False
        approaches = 0
        try:
            async with asyncio.timeout(45):
                while True:
                    snapshot = ctx.snapshot(radius=RADIUS)
                    unit = visible(snapshot, target_guid)
                    character = snapshot.get("character") or {}
                    if not character.get("alive"):
                        return SkillResult("needs_replan", "character died in combat")
                    if unit is None:
                        if melee_started:
                            await ctx.action("stop_attack")
                        return SkillResult("needs_replan", "fight target left observation range")
                    if not unit.get("alive"):
                        return SkillResult("done", f"defeated {target.get('name') or target_guid}")
                    if blocker := combat_target_blocker(unit):
                        if melee_started:
                            await ctx.action("stop_attack")
                        return SkillResult(
                            "needs_replan", f"{unit.get('name') or target_guid} is {blocker}."
                        )

                    maximum = character.get("max_health") or 0
                    health = character.get("health") or 0

                    distance = unit["distance"]
                    if distance > 4 and (standoff is None or distance > standoff + 0.5):
                        if approaches >= 3:
                            return SkillResult("needs_replan", "could not reach combat range")
                        if standoff is None:
                            moved = await self._approach(ctx, unit, distance=3)
                        else:
                            moved = await self._move_into_spell_range(
                                ctx, character, unit, standoff
                            )
                        if moved.status != "done":
                            return moved
                        approaches += 1
                        continue
                    if distance > 4 and distance < minimum:
                        return SkillResult(
                            "needs_replan", "target is inside the spell's minimum range"
                        )
                    approaches = 0

                    await ctx.action("face", guid)
                    if distance <= 4 and not melee_started:
                        attack = await ctx.action("attack", guid)
                        if attack["result"] == "target_died":
                            return SkillResult(
                                "done", f"defeated {target.get('name') or target_guid}"
                            )
                        if attack["result"] != "started":
                            return action_result(attack, "started")
                        melee_started = True
                        continue

                    spells = {row["id"]: row for row in snapshot["spellbook"] if row.get("ready")}
                    if heal_spell in spells and health < maximum:
                        cast = await ctx.action("cast", heal_spell)
                        heal_spell = None
                        if cast["result"] in {"started", "launched"}:
                            await asyncio.sleep(0.3)
                            continue
                    if attack_spell in spells and distance >= spells[attack_spell].get(
                        "min_range_yards", 0
                    ):
                        spell_target = None if spells[attack_spell].get("around_caster") else guid
                        cast = await ctx.action("cast", attack_spell, spell_target)
                        reason = cast.get("reason") or ""
                        if reason == "bad_targets":
                            # A previously launched missile can kill the exact target
                            # while the next cast is awaiting its server response.
                            current = visible(ctx.snapshot(radius=RADIUS), target_guid)
                            if current and current.get("alive") is False:
                                return SkillResult(
                                    "done", f"defeated {target.get('name') or target_guid}"
                                )
                            if melee_started:
                                await ctx.action("stop_attack")
                            return action_result(cast, "launched")
                        if "equipped_item" in reason:
                            attack_spell = None
                            if standoff is not None and distance > 4:
                                return action_result(cast, "launched")
                        elif standoff is not None and distance > 4 and cast["result"] != "launched":
                            if reason == "out_of_range" and not range_retry:
                                range_retry = True
                                standoff = max(minimum + 0.5, standoff - 4.0)
                                continue
                            return action_result(cast, "launched")
                    await asyncio.sleep(0.3)
        except TimeoutError:
            if melee_started:
                await ctx.action("stop_attack")
            return SkillResult("needs_replan", "fight timed out")

    async def rest(self, ctx) -> SkillResult:
        requested = ctx.inputs.get("item")
        resource = "health"
        used_item = False
        for _ in range(62 if requested is not None else 40):
            snapshot = ctx.snapshot(radius=RADIUS)
            character = snapshot.get("character") or {}
            if not character.get("alive"):
                return SkillResult("needs_replan", "character is not alive")
            if character.get("in_combat") or active_attackers(snapshot):
                return SkillResult("needs_replan", "combat interrupted rest")
            if hazard := rest_interruption(snapshot):
                return SkillResult("needs_replan", f"{hazard} interrupted rest")
            item = None
            if requested is not None and not used_item:
                item = carried_item(snapshot["inventory"], requested)
                if item is None:
                    return SkillResult("needs_replan", "requested rest item is absent or ambiguous")
                if any(
                    row.get("entry") == item["entry"] and row.get("effect") == "Drink"
                    for row in snapshot.get("consumables", ())
                ):
                    resource = "mana"
            value = character.get(resource)
            maximum = character.get("max_" + resource)
            if not maximum or value is None:
                return SkillResult("needs_replan", f"{resource} capacity is not observed")
            if value >= maximum:
                return SkillResult("done", f"recovered to {value}/{maximum} {resource}")
            if item is not None:
                result = await ctx.action("use_item", int(item["guid"], 16))
                if result["result"] not in {"started", "launched"}:
                    return action_result(result, "launched")
                used_item = True
            await asyncio.sleep(0.5)
        return SkillResult("progress", f"resting below target {resource}")

    async def equip(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot()
        equipped = {row["guid"] for row in snapshot["equipment"] if row}
        item = carried_item(
            [
                row
                for row in snapshot["inventory"]
                if row["guid"] not in equipped and not row.get("equipped_bag")
            ],
            ctx.inputs["item"],
        )
        slot = equipment_slot(ctx.inputs.get("slot"))
        if "slot" in ctx.inputs and slot is None:
            return SkillResult("needs_replan", "unknown equipment slot")
        if item is None:
            return SkillResult(
                "needs_replan", "no unequipped copy of the requested item is carried"
            )
        result = await ctx.action("equip_item", int(item["guid"], 16), slot)
        name = item.get("name") or f"item {item['entry']}"
        if result["result"] == "equipped" and (slot_name := result.get("slot_name")):
            return SkillResult("done", f"Equipped {name} in {slot_name}")
        if slot is not None and result.get("reason") == "item_cant_be_equipped":
            return SkillResult(
                "needs_replan",
                f"The server rejected {name} for {EQUIPMENT_SLOT_NAMES[slot]}. "
                "Omit slot to let the server choose its normal slot.",
            )
        return action_result(result, "equipped")

    async def repair(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        name = ctx.inputs["target"]
        vendor = combat_target(snapshot, name)
        if vendor is None or vendor.get("type") != "creature" or not vendor.get("can_repair"):
            return SkillResult("needs_replan", "requested repair vendor is not visible")
        moved = await self._approach(ctx, vendor)
        if moved.status != "done":
            return moved
        slot = equipment_slot(ctx.inputs.get("slot"))
        if "slot" in ctx.inputs and slot is None:
            return SkillResult("needs_replan", "unknown equipment slot")
        equipment = ctx.snapshot()["equipment"]
        if slot is not None and (slot >= len(equipment) or equipment[slot] is None):
            return SkillResult("needs_replan", "requested slot has no equipped item")
        selected = equipment if slot is None else [equipment[slot]]
        damaged = [
            item
            for item in selected
            if item and item.get("max_durability", 0) > item.get("durability", 0)
        ]
        if not damaged:
            return SkillResult("done", "no damaged equipment selected")
        damaged.sort(
            key=lambda item: (
                WEAPON_SLOTS.index(item["slot_name"])
                if item.get("slot_name") in WEAPON_SLOTS
                else len(WEAPON_SLOTS)
            )
        )
        repaired = 0
        spent = 0
        vendor_guid = int(vendor["guid"], 16)
        for item in damaged:
            result = await ctx.action("repair_item", int(item["guid"], 16), vendor_guid)
            status = result["result"]
            if status == "repaired":
                repaired += 1
                spent += result.get("money_spent", 0)
            elif status != "already_repaired":
                reason = result.get("reason") or status
                if repaired or status == "partial":
                    spent += result.get("money_spent", 0)
                    return SkillResult(
                        "progress", f"repaired {repaired} items for {spent} copper; {reason}"
                    )
                return SkillResult("needs_replan", reason)
        return SkillResult("done", f"repaired {repaired} items for {spent} copper")

    async def loot(self, ctx) -> SkillResult:
        target = ctx.inputs["target"]
        item = ctx.inputs.get("item")
        if (number := numeric_reference(item)) is not None:
            item = number
        observed = matches(ctx.snapshot(radius=RADIUS), target)
        candidates = [unit for unit in observed if is_loot_target(unit)]
        if not candidates:
            if any(unit.get("gathering_requirements") for unit in observed):
                return SkillResult("needs_replan", f"{target} is a resource node. Use gather.")
            if any(unit.get("alive") and unit.get("type") != "gameobject" for unit in observed):
                return SkillResult("needs_replan", f"{target} is visible and alive")
            return SkillResult("needs_replan", "no matching corpse or container is visible")
        last_reason = "matching loot is empty or unavailable"
        for unit in candidates[:3]:
            distance = 2 if unit.get("type") == "gameobject" else 4
            moved = await self._approach(ctx, unit, distance)
            if moved.status != "done":
                return moved
            guid = int(unit["guid"], 16)
            opened = await ctx.action("loot", guid)
            if opened["result"] != "opened":
                if opened.get("reason") in {"chest_in_use", "not_visible", "server_released"}:
                    last_reason = opened["reason"]
                    continue
                return action_result(opened, "opened")
            try:
                if item is not None:
                    slot = (
                        item
                        if isinstance(item, str)
                        else next(
                            (row["slot"] for row in opened["items"] if row["item"] == item), None
                        )
                    )
                    if slot is None:
                        last_reason = f"item {item} was not found in matching loot windows"
                        continue
                    try:
                        result = await ctx.action("loot_item", slot)
                    except ValueError as exc:
                        return SkillResult("needs_replan", str(exc))
                    if result["result"] == "stored":
                        return SkillResult("done", f"looted item {item} from {target}")
                    return action_result(result, "stored")
                if not (opened["items"] or opened.get("gold")):
                    continue
                stored = 0
                failures = []
                for row in opened["items"]:
                    if reason := slot_blocker(row.get("slot_type", 0)):
                        last_reason = reason
                        continue
                    result = await ctx.action("loot_item", row["slot"])
                    if result["result"] == "stored":
                        stored += 1
                        continue
                    # A rejected slot does not invalidate the other slots or money.
                    # Stop on an unknown outcome or loss of the original window.
                    reason = result.get("reason") or result["result"]
                    if reason in {
                        "timeout",
                        "no_loot_window",
                        "loot_window_changed",
                        "server_released",
                    }:
                        if stored:
                            return SkillResult("progress", f"stored {stored} loot slots; {reason}")
                        return action_result(result, "stored")
                    failures.append(reason)
                collected = False
                if opened.get("gold"):
                    coins = await ctx.action("loot_money")
                    collected = coins["result"] == "collected"
                    if not collected:
                        failures.append(coins.get("reason") or coins["result"])
                if failures:
                    reason = ", ".join(dict.fromkeys(failures))
                    if stored or collected:
                        money = f", {opened['gold']} copper" if collected else ""
                        return SkillResult(
                            "progress", f"stored {stored} loot slots{money}; {reason}"
                        )
                    return SkillResult("needs_replan", reason)
                if collected:
                    return action_result(coins, "collected")
                if not stored:
                    return SkillResult("needs_replan", last_reason)
                return SkillResult("done", f"stored {stored} loot slots")
            finally:
                await ctx.action("release_loot")
        return SkillResult("needs_replan", last_reason)

    async def use(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        item = carried_item(snapshot["inventory"], ctx.inputs["item"])
        if item is None:
            return SkillResult("needs_replan", "requested item is absent or ambiguous")
        target_name = ctx.inputs.get("target")
        target = None
        if not self_target(snapshot, target_name):
            target = visible(snapshot, target_name)
            if target is None:
                return SkillResult(
                    "needs_replan",
                    f"{target_name!r} is out of sight. Find it before using the item.",
                )
        result = await ctx.action(
            "use_item", int(item["guid"], 16), int(target["guid"], 16) if target else None
        )
        if result["result"] in {"started", "launched"}:
            if item.get("entry") == HEARTHSTONE_ITEM:
                outcome = await ctx.action("wait_for_hearthstone", snapshot["event_sequence"])
                return action_result(outcome, "arrived")
            # Cast acceptance is not quest progress. Let an observed item
            # cast/channel finish before a new movement or attack cancels it.
            if item.get("activation") and result["result"] == "started":
                outcome = await ctx.action(
                    "wait_for_item_cast", result["spell"], snapshot["event_sequence"]
                )
                return action_result(outcome, "launched")
            return SkillResult("done", result["result"])
        if target and result.get("reason") == "out_of_range":
            return SkillResult(
                "needs_replan", f"{target_name} is out of range. Approach before using the item."
            )
        if target and result.get("reason") in {"bad_targets", "item_requires_implicit_target"}:
            return SkillResult(
                "needs_replan", "item rejected that target; use target self for a self-use item"
            )
        return action_result(result, "started")

    async def turn_in(self, ctx, *, inputs=None) -> SkillResult:
        inputs = inputs or ctx.inputs
        quest = inputs["quest"]
        target = inputs["target"]
        if len(matches(ctx.snapshot(radius=RADIUS), target)) > 1:
            return SkillResult("needs_replan", "reward recipient is ambiguous; use its GUID")
        moved = await self._goto(ctx, target)
        if moved.status != "done":
            return moved
        snapshot = ctx.snapshot(radius=RADIUS)
        unit = visible(snapshot, target, alive=True)
        if unit is None:
            return SkillResult("needs_replan", "reward giver is no longer visible")
        guid = int(unit["guid"], 16)
        dialog = snapshot["dialog"] or {}
        if (
            dialog.get("kind") == "offer_reward"
            and dialog.get("guid") == guid
            and dialog.get("quest_id") == quest
        ):
            offered = dialog
        else:
            offered = await ctx.action("complete_quest", guid, quest)
        if (
            offered.get("kind") == "request_items"
            and offered.get("completable") == "not_completable"
        ):
            return SkillResult("needs_replan", "server reports unmet quest requirements")
        if offered.get("kind") != "offer_reward":
            if offered.get("reason") == "timeout":
                return SkillResult(
                    "needs_replan",
                    f"Requesting the quest {quest} reward from {unit['name']} timed out.",
                )
            return SkillResult(
                "needs_replan", offered.get("reason") or offered.get("kind") or offered["result"]
            )
        choices = offered.get("choice_item_rewards")
        choice = None if choices == [] else inputs.get("choice")
        if choices and len(choices) > 1 and choice is None:
            return await self._reward_issue(
                ctx,
                guid,
                target,
                "Select a reward from the open offer.",
                waiting=True,
            )
        result = await ctx.action("choose_reward", guid, quest, 0 if choice is None else choice)
        if result.get("reason") == "timeout":
            return await self._reward_issue(
                ctx,
                guid,
                target,
                f"Claiming the quest {quest} reward from {unit['name']} timed out after an offer.",
            )
        if result.get("choices"):
            labels = ", ".join(
                f"{row['choice_index']} ({row.get('name') or row['item']})"
                for row in result["choices"]
            )
            return await self._reward_issue(
                ctx,
                guid,
                target,
                f"Choose one of the offered rewards: {labels}",
            )
        return action_result(result, "rewarded")

    async def _reward_issue(self, ctx, guid, target, reason, *, waiting=False):
        status = await ctx.action("quest_status", guid)
        if status.get("result") == "read" and status.get("marker") in {
            "none",
            "yellow_exclamation",
            "gray_question_mark",
            "chat_bubble",
        }:
            return SkillResult(
                "needs_replan",
                f"{target} showed the reward choices, but the server reports no reward marker "
                "there. The reward is still pending. Check the objective for the recipient.",
            )
        if waiting and status.get("marker") in {"yellow_question_mark", "blue_question_mark"}:
            return SkillResult(WAITING_FOR_REWARD, reason)
        return SkillResult("needs_replan", reason)

    async def wait(self, _ctx) -> SkillResult:
        await asyncio.sleep(6)
        return SkillResult("done", "waited for a new observation")
