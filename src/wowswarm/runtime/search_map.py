"""Bounded exploration maps assembled from client observations."""

import asyncio
import itertools
import json
import math
import re
from collections import defaultdict
from contextlib import suppress
from pathlib import Path

from wowswarm.inference import InferenceError
from wowswarm.navigation import NavigationError
from wowswarm.perception.player_map import player_map_inputs
from wowswarm.runtime.replay_protocol import SkillResult
from wowswarm.runtime.search_learning import SearchLearner

_CELL = 25
_COMPASS = {
    "north": (1, 0), "south": (-1, 0), "west": (0, 1), "east": (0, -1),
    "northwest": (1, 1), "northeast": (1, -1), "southwest": (-1, 1), "southeast": (-1, -1),
}
_DIRECTIONS = re.compile(r"\b(" + "|".join(_COMPASS) + r")\b", re.IGNORECASE)
_ROAD = re.compile(r"\b(?:road|path|trail|highway)\b", re.IGNORECASE)
_EVENTS = ("move_sample", "move_finished", "entered_world", "teleported", "quest_accepted")

MAP_SEARCH_SPEC = {
    "description": "Have the search learner investigate a quest clue for an unseen target.",
    "input_schema": {
        "quest": {"type": "integer", "required": True},
        "target": {"type": "string", "required": True, "minLength": 1},
    },
    "tags": ("exploration", "navigation"),
}

MAP_SEARCH_INSTRUCTIONS = """
For an unseen target with a quest listed in search_available, use
map_search(quest,target). The search learner chooses and tests waypoints.
Once the target appears, approach it and complete the quest normally.
"""


def road_clue(quest):
    text = " ".join(quest.get(key) or "" for key in ("objective_text", "details"))
    parts = re.split(r"\$[bB]|(?<=[.!?])\s+|\n", text)
    for index, sentence in enumerate(parts):
        direction = _DIRECTIONS.search(sentence)
        if direction and _ROAD.search(sentence):
            excerpt = sentence.strip()
            if index + 1 < len(parts) and re.search(
                r"\b(?:near|by|beside|next to|camp)\b", parts[index + 1], re.IGNORECASE,
            ):
                excerpt += " " + parts[index + 1].strip()
            return direction[0].lower(), excerpt[:260]
    return None


def _xy(position):
    return position["x"], position["y"]


def _tile(point, size=_CELL):
    return tuple(math.floor((axis + size / 2) / size) for axis in point)


class SearchMap:
    def __init__(
        self, player, report_path: Path | None = None, learner: SearchLearner | None = None,
    ):
        self.player = player
        self.report_path = report_path
        self.learner = learner
        self.guesses = defaultdict(list)
        self.journal = None
        self.cursor = 0
        self.event_map = None
        self.anchors = {}
        self.anchor_path = report_path.with_name("search-anchors.json") if report_path else None
        if self.anchor_path is not None:
            with suppress(OSError, ValueError, TypeError):
                saved = json.loads(self.anchor_path.read_text())
                if isinstance(saved, dict):
                    self.anchors = {
                        int(quest): (map_id, tuple(position), giver)
                        for quest, (map_id, position, giver) in saved.items()
                    }
        self.traversed = defaultdict(set)
        self.world = defaultdict(set)
        self.checked = defaultdict(set)
        self.failed = defaultdict(set)
        self.active = None
        self.checking = False

    def observe(self, snapshot):
        char = snapshot.get("character") or {}
        position = char.get("position")
        if not position:
            return
        map_id = char["map_id"]
        if self.journal != snapshot["journal_id"]:
            self.journal = snapshot["journal_id"]
            self.cursor = 0
            self.event_map = None
        anchors_changed = False
        for event in self.player.events(_EVENTS, after=self.cursor):
            if event["kind"] in {"entered_world", "teleported"}:
                self.event_map = event.get("map", self.event_map)
            if event["kind"] == "quest_accepted" and event.get("giver_position"):
                self.anchors[event["quest_id"]] = (
                    event["map_id"], _xy(event["giver_position"]), event["giver_name"],
                )
                anchors_changed = True
            elif event.get("position") and self.event_map is not None:
                self._visit(self.event_map, _xy(event["position"]))
        self.cursor = snapshot["event_sequence"]
        self._visit(map_id, _xy(position))
        if anchors_changed and self.anchor_path is not None:
            temporary = self.anchor_path.with_suffix(".tmp")
            with suppress(OSError):
                temporary.write_text(json.dumps(self.anchors) + "\n")
                temporary.replace(self.anchor_path)

    def _visit(self, map_id, point):
        self.traversed[map_id].add(_tile(point))
        self.world[map_id].add(_tile(point, 500))
        if self.checking and self.active and self.anchors[self.active[0]][0] == map_id:
            self.checked[self.active].add(_tile(point))

    def observations(self, snapshot, quest_filter=None):
        self.observe(snapshot)
        char = snapshot.get("character")
        if not char or not char.get("position"):
            return {}
        map_id, here = char["map_id"], _xy(char["position"])
        for quest_id in snapshot["quest_log"]:
            if quest_filter is not None and quest_id != quest_filter:
                continue
            quest = snapshot["quests"].get(quest_id, {})
            clue, anchor = road_clue(quest), self.anchors.get(quest_id)
            if not clue or not anchor or anchor[0] != map_id:
                continue
            direction, quote = clue
            _, origin, giver = anchor
            key = self.active if self.active and self.active[0] == quest_id else None
            checked = self.checked.get(key, set())
            failed = self.failed.get(key, set())
            roads = self._roads(self.player.nearby_roads(125), here)
            local = self._render(here, origin, map_id, roads, checked)
            waypoints, waypoint_source = self._waypoints(
                here, origin, direction, roads, checked, failed,
            )
            report = {
                "quest": quest.get("title"), "objective": quest.get("objective_text"),
                "clue": quote, "origin": giver,
                "player_north_west": self._offset(here, origin),
                "legend": "@ player, G giver, . traversed, + checked, = nearby road, ? unvisited",
                "local_map": local,
                "world_map": self._world_map(snapshot, here, map_id, origin),
                "next_waypoints": waypoints, "next_waypoint_source": waypoint_source,
            }
            self._save(report, quest_id, origin, here, char)
            return report
        return {}

    def _save(self, report, quest_id, origin, here, character):
        if self.report_path is None:
            return
        center = _tile(here)
        pins = []
        for guess in self.guesses[quest_id][-8:]:
            coordinate = (origin[0] + guess["north"], origin[1] + guess["west"])
            x, y = _tile(coordinate)
            pins.append({**guess, "cell": [center[0] + 4 - x, y - center[1] + 3]})
        temporary = self.report_path.with_suffix(".tmp")
        view = {
            "map": character["map_id"], "zone": (character.get("location") or {}).get("zone_id"),
            "origin": origin, "north_top": (center[0] + 4) * _CELL,
            "west_left": (center[1] - 3) * _CELL,
        }
        with suppress(OSError):
            temporary.write_text(json.dumps({**report, "guesses": pins, "view": view}) + "\n")
            temporary.replace(self.report_path)

    @staticmethod
    def _roads(roads, here):
        points = set()
        for segment in roads.get("segments", ()):
            for start, end in itertools.pairwise(segment["points"]):
                count = max(1, math.ceil(math.dist(start, end) / 12))
                for i in range(count + 1):
                    point = tuple(
                        round(a + (b - a) * i / count) for a, b in zip(start, end, strict=True)
                    )
                    if math.dist(point, here) <= 125:
                        points.add(point)
        return points

    @staticmethod
    def _offset(point, origin):
        return [round(a - b) for a, b in zip(point, origin, strict=True)]

    def _render(self, here, origin, map_id, roads, checked):
        player, giver = _tile(here), _tile(origin)
        road_tiles = {_tile(point) for point in roads}
        discovered = self.traversed[map_id]
        grid = []
        for x in range(player[0] + 4, player[0] - 5, -1):
            row = []
            for y in range(player[1] - 3, player[1] + 12):
                point = (x, y)
                row.append("@" if point == player else "G" if point == giver else
                           "+" if point in checked else "." if point in discovered else
                           "=" if point in road_tiles else "?")
            grid.append("".join(row))
        return {"cell_yards": _CELL, "north_up": True, "west_right": True, "rows": grid}

    def _world_map(self, snapshot, here, map_id, origin):
        player = _tile(here, 500)
        discovered = self.world[map_id]
        places = []
        for row in snapshot.get("travel", {}).get("places", ()):
            kind = row.get("kind")
            position = row.get("position")
            if (
                row.get("map_id") == map_id and kind in {"area", "poi"} and row.get("name")
                and position and all(axis in position for axis in ("x", "y"))
            ):
                places.append({
                    "name": row["name"], "source": "map pin" if kind == "poi" else "area discovery",
                    "north_west": self._offset(_xy(position), origin),
                })
        return {
            "zone": (snapshot["character"].get("location") or {}).get("zone"),
            "landmarks": places[-8:],
            "cell_yards": 500,
            "rows": [
                "".join("@" if (x, y) == player else "." if (x, y) in discovered else "?"
                        for y in range(player[1] - 2, player[1] + 3))
                for x in range(player[0] + 2, player[0] - 3, -1)
            ],
        }

    def _waypoints(self, here, origin, direction, roads, checked, failed):
        bearing = _COMPASS[direction]
        candidates = []
        for point in sorted(roads):
            if _tile(point) in checked | failed or not 40 <= math.dist(point, here) <= 125:
                continue
            score = (point[0] - here[0]) * bearing[0] + (point[1] - here[1]) * bearing[1]
            if score > 15:
                candidates.append((-score, abs(math.dist(point, here) - 95), point))
        chosen = []
        for _, _, point in sorted(candidates):
            if any(math.dist(point, previous) < 28 for previous in chosen):
                continue
            chosen.append(point)
            if len(chosen) == 3:
                break
        source = "road" if chosen else "probe"
        if not chosen:
            offsets = ((65, 0), (50, 35), (50, -35), (0, 55), (0, -55), (-45, 35), (-45, -35))
            for length, side in offsets:
                x, y = bearing
                point = (here[0] + length * x - side * y, here[1] + length * y + side * x)
                if _tile(point) not in checked | failed:
                    chosen.append(point)
                if len(chosen) == 3:
                    break
        return [
            {"north": north, "west": west}
            for north, west in (self._offset(point, origin) for point in chosen)
        ], source

    def _available_quests(self, snapshot):
        self.observe(snapshot)
        map_id = (snapshot.get("character") or {}).get("map_id")
        return {
            quest: snapshot["quests"][quest] for quest in snapshot["quest_log"]
            if quest in self.anchors and self.anchors[quest][0] == map_id
            and road_clue(snapshot["quests"].get(quest, {}))
        }

    def available(self, snapshot):
        return [quest.get("title") for quest in self._available_quests(snapshot).values()]

    def matching_quest(self, snapshot, target):
        if not isinstance(target, str) or not target.strip():
            return None
        text = re.compile(rf"(?<!\w){re.escape(target.strip())}(?!\w)", re.IGNORECASE)
        matches = [
            quest_id for quest_id, quest in self._available_quests(snapshot).items()
            if text.search(quest.get("objective_text") or "")
        ]
        return matches[0] if len(matches) == 1 else None

    async def search(self, ctx):
        quest, target = ctx.inputs["quest"], ctx.inputs["target"]
        if self.learner is None:
            return SkillResult("needs_replan", "No search learner is configured.")
        self.active = (quest, target.casefold())
        for _ in range(7):
            snapshot = ctx.snapshot(radius=None)
            if self._seen(target.casefold(), snapshot):
                return SkillResult("done", "Search target is now observed. Approach it by name.")
            coverage = self.observations(snapshot, quest)
            if not coverage:
                return SkillResult("needs_replan", "No anchored clue for this quest and map.")
            guesses = self.guesses[quest]
            evidence = {**coverage, "previous_guesses": [
                guess for guess in guesses if guess["target"].casefold() == self.active[1]
            ]}
            images = []
            if self.learner.player_view:
                character = snapshot["character"]
                _, origin, _ = self.anchors[quest]
                here = _xy(character["position"])
                bearing, _ = road_clue(snapshot["quests"][quest])
                waypoints = self._visual_waypoints(here, origin, bearing)
                if not waypoints:
                    return SkillResult("needs_replan", "No unchecked waypoint nearby.")
                images = await asyncio.to_thread(
                    player_map_inputs, character, snapshot.get("explored_area_flags") or [], origin,
                    waypoints,
                )
                evidence = {key: evidence[key] for key in (
                    "quest", "objective", "clue", "origin", "player_north_west", "previous_guesses",
                )}
                evidence["waypoints"] = waypoints
            try:
                point = await self.learner.propose(target, evidence, images)
            except (ValueError, TimeoutError, InferenceError) as error:
                return SkillResult("needs_replan", str(error) or "Search learner timed out.")
            guess = {**point, "target": target, "status": "checking"}
            guesses.append(guess)
            self.guesses[quest] = guesses[-8:]
            self.observations(ctx.snapshot(), quest)
            try:
                outcome = await self._search(ctx, point)
            except BaseException:
                guess["status"] = "interrupted"
                raise
            else:
                guess.update(status=outcome.status, result=outcome.reason)
                self.learner.record(
                    "search_waypoint_checked", **guess, player_map_images=len(images),
                )
            finally:
                self.observations(ctx.snapshot(), quest)
            snapshot = ctx.snapshot(radius=None)
            if self._seen(target.casefold(), snapshot):
                return SkillResult("done", "Search target is now observed. Approach it by name.")
            if not snapshot["character"]["alive"] or snapshot.get("transport"):
                return outcome
        return SkillResult("done", "Search checked several waypoints. Reassess the current area.")

    @staticmethod
    def _seen(name, snapshot):
        return any((unit.get("name") or "").casefold() == name for unit in snapshot["nearby"])

    def _visual_waypoints(self, here, origin, bearing):
        north, west = _COMPASS[bearing]
        angle = math.atan2(north, west)
        excluded = (self.checked[self.active] | self.failed[self.active]
                    | {_tile(here)})
        for headings in ((0, 1, -1), (2, -2, 3, -3, 4)):
            options = []
            for index in headings:
                direction = angle + index * math.pi / 4
                probe = (here[0] + 80 * math.sin(direction), here[1] + 80 * math.cos(direction))
                if _tile(probe) in excluded:
                    continue
                x, y = self._offset(probe, origin)
                options.append({"number": len(options) + 1, "north": x, "west": y})
            if options:
                return options
        return []

    async def _search(self, ctx, offsets):
        snapshot = ctx.snapshot(radius=None)
        char = snapshot["character"]
        quest, name = ctx.inputs["quest"], ctx.inputs["target"].casefold()
        anchor = self.anchors.get(quest)
        if quest not in snapshot["quest_log"] or not anchor or anchor[0] != char["map_id"]:
            return SkillResult("needs_replan", "No observed search anchor on this map.")
        if self._seen(name, snapshot):
            return SkillResult("done", "Search target is now observed. Approach it by name.")
        self.active = (quest, name)
        _, origin, _ = anchor
        point = (origin[0] + offsets["north"], origin[1] + offsets["west"])
        here = _xy(char["position"])
        if not 10 <= math.dist(here, point) <= 170:
            return SkillResult("needs_replan", "Choose a waypoint within 170 yards.")
        if _tile(point) in self.checked[self.active] | self.failed[self.active]:
            return SkillResult("needs_replan", "Waypoint already checked or blocked.")
        start_map = char["map_id"]
        try:
            ground = await ctx.action(
                "project_walkable", *point, char["position"]["z"], search=(5, 5, 22),
            )
        except NavigationError as exc:
            return SkillResult("needs_replan", str(exc))
        if ground is None or math.dist(ground[:2], point) > 8:
            self.failed[self.active].add(_tile(point))
            return SkillResult("needs_replan", "No walkable ground near the waypoint.")
        self.checking = True
        try:
            moved = await ctx.action("move_to", *ground, max_yards=120)
        finally:
            snapshot = ctx.snapshot(radius=None)
            try:
                self.observe(snapshot)
            finally:
                self.checking = False
        if snapshot["character"]["map_id"] != start_map:
            return SkillResult("needs_replan", "The map changed during the search.")
        if self._seen(name, snapshot):
            return SkillResult("done", "Search target is now observed. Approach it by name.")
        if moved["result"] in {"arrived", "partial"} and math.dist(
            _xy(snapshot["character"]["position"]), here,
        ) > 5:
            return SkillResult("done", "Checked new ground. The target remains out of sight.")
        self.failed[self.active].add(_tile(point))
        reason = moved.get("reason", moved["result"])
        return SkillResult("needs_replan", f"Waypoint was not reached: {reason}.")
