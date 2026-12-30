"""Bounded exploration maps assembled from client observations."""

import asyncio
import itertools
import json
import math
import re
import time
from collections import defaultdict
from contextlib import suppress
from functools import partial
from pathlib import Path

from wowswarm.client.client import guard_route
from wowswarm.inference import InferenceError
from wowswarm.navigation import NavigationError
from wowswarm.perception.player_map import player_map_inputs
from wowswarm.roads import DEFAULT_ROAD_SNAP
from wowswarm.runtime.exploration import MAX_LEG, Exploration, xyz
from wowswarm.runtime.replay_protocol import SkillRef, SkillResult
from wowswarm.runtime.search_learning import ROUTE_HEADINGS, SearchLearner, WaypointLearning
from wowswarm.runtime.services import search_contact, search_satisfied
from wowswarm.runtime.spatial import Hypotheses, Region, dot_location, in_area, offset

_CELL = 25
_ROAD_VIEW_YARDS = 125
_COMPASS = {
    "north": (1, 0),
    "south": (-1, 0),
    "west": (0, 1),
    "east": (0, -1),
    "northwest": (1, 1),
    "northeast": (1, -1),
    "southwest": (-1, 1),
    "southeast": (-1, -1),
}
_DIRECTIONS = re.compile(r"\b(" + "|".join(_COMPASS) + r")\b", re.IGNORECASE)
_ROAD = re.compile(r"\b(?:road|path|trail|highway)\b", re.IGNORECASE)
_EVENTS = ("move_sample", "move_finished", "entered_world", "teleported", "quest_accepted")
MAP_SEARCH_REVISION = "47"
LOCAL_SEARCH_REVISION = "57"
HIERARCHICAL_SEARCH_REVISION = "58"
LOCAL_BEARINGS = ("N", "NW", "W", "SW", "S", "SE", "E", "NE")
LOCAL_SEARCH_INSTRUCTIONS = """
Use map_search(target,quest) for a missing quest target or map_search(target)
for other unseen targets. Each call walks to one reachable viewpoint and checks
for the target, remembering earlier scans. Set target_kind to match the interaction.
A corpse can be a quest target even without loot. Use lootable to collect loot.
Movement alone does not confirm finding the target.
"""
_ROUTE_MAX_YARDS = 170
_ROUTE_ARRIVAL_TOLERANCE = 12

MAP_SEARCH_SPEC = {
    "description": "Request a route to search for an unseen target or run the ready route.",
    "input_schema": {
        "quest": {"type": "integer"},
        "target": {"type": "string", "required": True, "minLength": 1},
    },
    "tags": ("exploration", "navigation"),
}

MAP_SEARCH_INSTRUCTIONS = """
For an unseen target with a quest listed in search_available, use
map_search(target,quest). Include the quest if it has relevant clues. For a
stalled search in map_search_recovery, use map_search(target) to check unexplored
ground with the learner. A queued waypoint request is background learning.
While map_search_learning is pending, take another useful local action. When
it is ready, use map_search with the published target and quest, if present,
to run its skill route and check the waypoint. Once the target appears, approach it by name.
"""


def road_clue(quest):
    text = " ".join(quest.get(key) or "" for key in ("objective_text", "details"))
    parts = re.split(r"\$[bB]|(?<=[.!?])\s+|\n", text)
    for index, sentence in enumerate(parts):
        direction = _DIRECTIONS.search(sentence)
        if direction and _ROAD.search(sentence):
            excerpt = sentence.strip()
            if index + 1 < len(parts) and re.search(
                r"\b(?:near|by|beside|next to|camp)\b",
                parts[index + 1],
                re.IGNORECASE,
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
        self,
        player,
        report_path: Path | None = None,
        learner: SearchLearner | None = None,
        *,
        journal_path: Path | None = None,
        background_learning: bool = False,
        local_exploration: bool = False,
        hierarchical_search: bool = False,
        directions=None,
        record=None,
        movement_revision: str = "43",
    ):
        self.player = player
        self.movement_revision = movement_revision
        self.report_path = report_path
        self.directions = directions
        self.hierarchical_search = hierarchical_search
        local_exploration = local_exploration or hierarchical_search
        if local_exploration and learner:
            raise ValueError("Choose one search policy")
        self.exploration = (
            Exploration(player, report_path.with_name("exploration.json") if report_path else None)
            if local_exploration
            else None
        )
        self.record = learner.record if learner else record
        self.learner = learner
        self.learning = WaypointLearning(learner) if background_learning and learner else None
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
        self.origins = {}
        self.checking = False
        if journal_path:
            self.restore_traversal(journal_path)

    def restore_traversal(self, path):
        """Restore recent movement observations from prior client sessions."""
        with suppress(OSError), path.open("rb") as stream:
            if offset := max(0, stream.seek(0, 2) - 2 * 1024 * 1024):
                stream.seek(offset)
                stream.readline()
            else:
                stream.seek(0)
            map_id = None
            journal = None
            for line in stream:
                try:
                    row = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("journal_id") != journal:
                    journal, map_id = row.get("journal_id"), None
                if row.get("kind") in {"entered_world", "teleported"}:
                    map_id = row.get("map", map_id)
                if (
                    map_id is not None
                    and row.get("kind") in _EVENTS
                    and (position := row.get("position"))
                ):
                    self._visit(map_id, _xy(position))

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
                    event["map_id"],
                    _xy(event["giver_position"]),
                    event["giver_name"],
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
        if self.checking and self.active and self.active[0] == map_id:
            self.checked[self.active].add(_tile(point))

    def observations(self, snapshot, quest_filter=None, *, road_view=None):
        self.observe(snapshot)
        char = snapshot.get("character")
        if not char or not char.get("position"):
            return {}
        map_id, here = char["map_id"], _xy(char["position"])
        key = self.active if self.active and self.active[0] == map_id else None
        if key and (quest_filter is None or key[1] == quest_filter):
            _, quest_id, _ = key
        else:
            key = None
            quest_id = (
                quest_filter
                if quest_filter is not None
                else next(
                    iter(self._eligible_quests(snapshot)),
                    None,
                )
            )
            if quest_id is None:
                return {}
        if quest_id is not None and quest_id not in snapshot["quest_log"]:
            return {}
        quest = snapshot["quests"].get(quest_id, {})
        anchor = self.anchors.get(quest_id)
        bearing, quote = road_clue(quest) or (None, (quest.get("details") or "")[:480])
        # A compass bearing only has a meaning relative to its observed quest giver.
        if anchor and anchor[0] == map_id:
            _, origin, label = anchor
        else:
            bearing = None
            origin = self.origins.setdefault(key, here) if key else here
            label = "Search start"
        checked = self.checked.get(key, set())
        failed = self.failed.get(key, set())
        if road_view is None:
            road_view = self.player.nearby_roads(_ROAD_VIEW_YARDS)
        roads = self._roads(road_view, here)
        if self.exploration:
            waypoints, source = [], "hierarchical" if self.hierarchical_search else "local"
        elif bearing:
            waypoints, source = self._waypoints(
                here,
                origin,
                bearing,
                roads,
                checked | self.traversed[map_id],
                failed,
            )
        else:
            waypoints = self._visual_waypoints(here, origin, None, map_id)
            source = "coverage"
        report = {
            "quest": quest.get("title"),
            "objective": quest.get("objective_text"),
            "clue": quote,
            "origin": label,
            "player_north_west": self._offset(here, origin),
            "legend": "@ player, G origin, . traversed, + checked, = nearby road, ? unvisited",
            "local_map": self._render(here, origin, map_id, roads, checked),
            "world_map": self._world_map(snapshot, here, map_id, origin),
            "next_waypoints": waypoints,
            "next_waypoint_source": source,
        }
        self._save(report, key, origin, here, char)
        return report

    def _save(self, report, key, origin, here, character):
        if self.report_path is None:
            return
        center = _tile(here)
        pins = []
        for guess in self.guesses.get(key, ())[-8:]:
            coordinate = (origin[0] + guess["north"], origin[1] + guess["west"])
            x, y = _tile(coordinate)
            pins.append({**guess, "cell": [center[0] + 4 - x, y - center[1] + 3]})
        temporary = self.report_path.with_suffix(".tmp")
        view = {
            "map": character["map_id"],
            "zone": (character.get("location") or {}).get("zone_id"),
            "origin": origin,
            "north_top": (center[0] + 4) * _CELL,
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
                    if math.dist(point, here) <= _ROAD_VIEW_YARDS:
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
                row.append(
                    "@"
                    if point == player
                    else "G"
                    if point == giver
                    else "+"
                    if point in checked
                    else "."
                    if point in discovered
                    else "="
                    if point in road_tiles
                    else "?"
                )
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
                row.get("map_id") == map_id
                and kind in {"area", "poi"}
                and row.get("name")
                and position
                and all(axis in position for axis in ("x", "y"))
            ):
                places.append(
                    {
                        "name": row["name"],
                        "source": "map pin" if kind == "poi" else "area discovery",
                        "north_west": self._offset(_xy(position), origin),
                    }
                )
        return {
            "zone": (snapshot["character"].get("location") or {}).get("zone"),
            "landmarks": places[-8:],
            "cell_yards": 500,
            "rows": [
                "".join(
                    "@" if (x, y) == player else "." if (x, y) in discovered else "?"
                    for y in range(player[1] - 2, player[1] + 3)
                )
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

    def _eligible_quests(self, snapshot):
        map_id = (snapshot.get("character") or {}).get("map_id")
        return {
            quest_id: quest
            for quest_id in snapshot["quest_log"]
            if (quest := snapshot["quests"].get(quest_id, {})).get("objective_text")
            and (quest_id not in self.anchors or self.anchors[quest_id][0] == map_id)
        }

    def available(self, snapshot):
        self.observe(snapshot)
        return [quest.get("title") for quest in self._eligible_quests(snapshot).values()]

    def matching_quest(self, snapshot, target):
        if not isinstance(target, str) or not target.strip():
            return None
        name = target.strip()
        variants = [name]
        if name.casefold().endswith(("ch", "sh", "s", "x", "z")):
            variants.append(name + "es")
        else:
            variants.append(name + "s")
        if len(name) > 1 and name[-1].casefold() == "y":
            variants.append(name[:-1] + "ies")
        text = re.compile(
            r"(?<!\w)(?:" + "|".join(map(re.escape, variants)) + r")(?!\w)", re.IGNORECASE
        )
        matches = [
            quest_id
            for quest_id, quest in self._eligible_quests(snapshot).items()
            if any(
                text.search(quest.get(field) or "")
                for field in ("title", "objective_text", "details")
            )
        ]
        return matches[0] if len(matches) == 1 else None

    def _quest_evidence(self, snapshot, explicit_quest, target):
        quest_id = explicit_quest
        if quest_id is None:
            quest_id = self.matching_quest(snapshot, target)
        quest = snapshot["quests"].get(quest_id, {})
        details = quest.get("details") or ""
        return {
            "quest": quest.get("title"),
            "objective": quest.get("objective_text"),
            "quest_details": details[:2400],
            "quest_details_truncated": len(details) > 2400,
        }

    def stalled_targets(self, snapshot, recent):
        attempts = {}
        for row in recent:
            target = row.get("args", {}).get("target")
            if not isinstance(target, str) or not target.strip():
                continue
            key = target.strip().casefold()
            if row.get("action") == "explore_for":
                attempts.pop(key, None)
            elif row.get("action") == "search_nearby":
                if row.get("status") in {"needs_replan", "progress"}:
                    count, _ = attempts.get(key, (0, target))
                    attempts[key] = (count + 1, target)
                else:
                    attempts.pop(key, None)
        return [
            target
            for key, (count, target) in attempts.items()
            if count >= 2 and not self._seen(key, snapshot)
        ]

    def learning_status(self, snapshot):
        learning = self.learning
        if learning is None:
            return None
        if learning.pending:
            return {"status": "pending", "target": learning.pending}
        publication = learning.published
        if publication is None or publication.expires <= time.monotonic():
            return None
        map_id, quest, name = publication.key
        if (
            snapshot["character"]["map_id"] != map_id
            or self._seen(name, snapshot)
            or quest is not None
            and quest not in snapshot["quest_log"]
        ):
            return None
        if publication.error:
            return {"status": "failed", "target": publication.target, "reason": publication.error}
        return {
            "status": "ready",
            "target": publication.target,
            **(publication.point or {}),
            **(
                {"quest": snapshot["quests"].get(quest, {}).get("title") or quest}
                if quest is not None
                else {}
            ),
        }

    async def search(self, ctx):
        quest, target = ctx.inputs.get("quest"), ctx.inputs["target"].strip()
        if self.learner is None and not self.exploration:
            return SkillResult("needs_replan", "No search learner is configured.")
        snapshot = ctx.snapshot(radius=None)
        character = snapshot["character"]
        if not target or not character.get("position"):
            return SkillResult("needs_replan", "Search requires a target name and a location.")
        map_id = character["map_id"]
        if self.hierarchical_search and quest is None:
            quest = self.matching_quest(snapshot, target)
        self.active = key = (map_id, quest, target.casefold())
        learning = self.learning
        if learning is not None:
            if learning.pending is not None:
                return SkillResult("done", "A waypoint request is pending. Continue local work.")
            published = learning.published
            if published is not None and published.key == key:
                learning.published = None
                if published.expires > time.monotonic():
                    if published.error:
                        return SkillResult("needs_replan", published.error)
                    if published.point is not None:
                        return await self._check_waypoint(
                            ctx,
                            key,
                            target,
                            published.origin,
                            published.point,
                            None,
                            published.image_count,
                        )
        anchor = self.anchors.get(quest)
        if anchor and anchor[0] == map_id:
            origin = anchor[1]
            bearing, _ = road_clue(snapshot["quests"].get(quest, {})) or (None, None)
        else:
            origin = self.origins.setdefault(key, _xy(character["position"]))
            bearing = None
        if self.exploration:
            return await self._explore(ctx, key, target, origin, bearing)
        for _ in range(7 if bearing else 1):
            snapshot = ctx.snapshot(radius=None)
            character = snapshot["character"]
            if not character["alive"] or character["map_id"] != map_id or snapshot.get("transport"):
                return SkillResult("needs_replan", "Search needs a living player on the same map.")
            if self._seen(target.casefold(), snapshot):
                return SkillResult("done", "Search target is now observed. Approach it by name.")
            if character.get("in_combat"):
                return SkillResult("needs_replan", "Combat interrupted the search.")
            road_view = self.player.nearby_roads(_ROAD_VIEW_YARDS)
            coverage = self.observations(snapshot, quest, road_view=road_view)
            if not coverage:
                return SkillResult("needs_replan", "The supplied quest is no longer observed.")
            guesses = self.guesses[key]
            evidence = {
                **coverage,
                **self._quest_evidence(snapshot, quest, target),
                "previous_guesses": list(guesses),
            }
            grounds = {}

            async def render():
                return []

            if self.learner.player_view:
                try:
                    waypoints, grounds = await self._reachable_waypoints(
                        ctx,
                        character,
                        origin,
                        bearing,
                        key,
                    )
                except NavigationError as error:
                    return SkillResult("needs_replan", str(error))
                if not waypoints:
                    return SkillResult("needs_replan", "No reachable unchecked waypoint nearby.")
                traversed = [(x * _CELL, y * _CELL) for x, y in self.traversed[map_id]]
                flags = snapshot.get("explored_area_flags") or []
                roads = [
                    tuple(map(tuple, segment["points"]))
                    for segment in road_view.get("segments", ())
                    if len(segment["points"]) > 1
                ]
                roads.extend(
                    self.player.observed_road_polylines(map_id, snapshot.get("travel", {}))
                )

                render = partial(
                    asyncio.to_thread,
                    player_map_inputs,
                    character,
                    flags,
                    origin,
                    waypoints,
                    traversed,
                    roads=tuple(dict.fromkeys(roads)),
                    road_view_radius=_ROAD_VIEW_YARDS,
                )
                evidence = {
                    key: evidence[key]
                    for key in (
                        "quest",
                        "objective",
                        "quest_details",
                        "quest_details_truncated",
                        "clue",
                        "origin",
                        "player_north_west",
                        "previous_guesses",
                    )
                }
                here = _xy(character["position"])
                choices = []
                for option in waypoints:
                    ground = grounds[(option["north"], option["west"])]
                    offset = self._offset(ground[:2], here)
                    scout = {"action": "scout_to", "destination": ground}
                    routes = {"scout": [scout]}
                    if road := await self._road_leg(here, ground, road_view):
                        routes["road"] = [road]
                    choices.append(
                        {**option, "relative_to_player_north_west": offset, "routes": routes}
                    )
                evidence["waypoints"] = choices
                evidence["known_landmarks"] = coverage["world_map"]["landmarks"]
                evidence["nearby_road"] = bool(road_view.get("segments"))
                evidence["road_distance_yards"] = road_view.get("distance")
            if learning is not None:
                learning.submit(key, target, origin, evidence, render)
                return SkillResult("done", "Waypoint learning queued. Continue local work.")
            images = await render()
            try:
                point = await self.learner.propose(target, evidence, images)
            except (ValueError, TimeoutError, InferenceError) as error:
                return SkillResult("needs_replan", str(error) or "Search learner timed out.")
            outcome = await self._check_waypoint(
                ctx,
                key,
                target,
                origin,
                point,
                grounds.get((point["north"], point["west"])),
                len(images),
            )
            snapshot = ctx.snapshot(radius=None)
            if self._seen(target.casefold(), snapshot):
                return SkillResult("done", "Search target is now observed. Approach it by name.")
            if not snapshot["character"]["alive"] or snapshot.get("transport"):
                return outcome
        return SkillResult("needs_replan", "The target is still out of sight. Reassess the area.")

    def _directed_region(self, snapshot, heading, prefer_road):
        char = snapshot["character"]
        here = xyz(char["position"])[:2]
        angle = LOCAL_BEARINGS.index(heading) * math.pi / 4
        center = offset(here, angle, 2 * MAX_LEG)
        if prefer_road and snapshot.get("travel"):
            # A distant road clue is of little help if we resume off the
            # road after a diversion. Bias toward an observed road in that
            # direction. Never look ahead along unobserved graph edges.
            lines = self.player.observed_road_polylines(char["map_id"], snapshot["travel"])
            points = [
                p[:2] for line in lines for p in line if math.dist(p[:2], here) <= 3 * MAX_LEG
            ]
            if points and min(math.dist(p, here) for p in points) > 35:
                best = min(points, key=lambda p: math.dist(p, center) + 0.25 * math.dist(p, here))
                if math.dist(best, center) < 2 * MAX_LEG:
                    return Region(best, "observed road", 1, road=True)
        return Region(center, "proposed bearing", 1, road=prefer_road)

    async def _explore(self, ctx, key, target, origin, bearing):
        engine = self.exploration
        kind = ctx.inputs.get("target_kind", "any")
        # Separate negative scans for different objectives sharing a name.
        state = engine.state(key if kind == "any" else (*key, kind), origin)
        state.target_kind = kind
        if kind in ("area", "service"):
            state.sighting = None
        self.origins[key] = state.origin
        before = ctx.snapshot(radius=None)
        stop = self._local_stop(before, key, state)
        if stop:
            return stop
        region = None
        if self.hierarchical_search:
            state.hypotheses = state.hypotheses or Hypotheses()
            anchor = self.anchors.get(key[1])
            region = state.hypotheses.choose(
                before, state.origin, key, anchor and anchor[0] == key[0]
            )
            engine.save()
        # Quest-relative directions keep their original frame across detours.
        # A standalone heading without an anchor remains player-relative.
        heading = ctx.inputs.get("heading")
        marker = dot_location(before, key[2])
        if heading and not state.sighting:
            if marker:
                region = Region(marker[:2], "minimap", 1, height=marker[2])
            elif ctx.inputs.get("from_origin"):
                angle = LOCAL_BEARINGS.index(heading) * math.pi / 4
                here = xyz(before["character"]["position"])
                along = sum(
                    (here[i] - state.origin[i]) * v
                    for i, v in enumerate((math.cos(angle), math.sin(angle)))
                )
                center = offset(state.origin, angle, max(MAX_LEG, along + MAX_LEG))
                region = Region(
                    center, "origin bearing", 1, road=ctx.inputs.get("prefer_road", False)
                )
                bearing = None
            else:
                region = self._directed_region(
                    before, heading, ctx.inputs.get("prefer_road", False)
                )
            if state.hypotheses:
                state.hypotheses.active = None
        elif self.directions and not state.sighting and not marker:
            tip = self.directions(key)
            if tip:
                region = tip
                if state.hypotheses:
                    state.hypotheses.active = None
        try:
            direction = _COMPASS.get(bearing)
            if heading and ctx.inputs.get("from_origin"):
                angle = LOCAL_BEARINGS.index(heading) * math.pi / 4
                direction = (math.cos(angle), math.sin(angle))
            proposal = await engine.propose(before, state, direction, region)
        except NavigationError as exc:
            return SkillResult("needs_replan", str(exc))
        fresh = ctx.snapshot(radius=None)
        stop = self._local_stop(fresh, key, state)
        if stop:
            return stop
        if not proposal:
            if state.hypotheses:
                state.hypotheses.update([], blocked=True)
                engine.save()
            return SkillResult("needs_replan", "No reachable search viewpoint nearby.")
        if math.dist(xyz(before["character"]["position"]), xyz(fresh["character"]["position"])) > 5:
            return SkillResult("needs_replan", "Player moved while evaluating search routes.")
        destination, points = proposal
        north, west = self._offset(destination[:2], state.origin)
        point = dict(north=north, west=west, source="local")
        region = state.search_region(region)
        if region:
            point.update(
                source="hierarchical",
                evidence=region.evidence,
                region=region.center,
                phase="transit"
                if region.distance(xyz(before["character"]["position"])) > MAX_LEG
                else "inspect",
            )
        if self.record:
            self.record("search_waypoint_proposed", target=target, **point, player_map_images=0)
        return await self._check_waypoint(
            ctx, key, target, state.origin, point, destination, 0, local=(state, points)
        )

    def _local_stop(self, snapshot, key, state):
        char = snapshot["character"]
        map_id, quest, name = key
        if (
            char["map_id"] != map_id
            or not char.get("position")
            or (quest is not None and quest not in snapshot["quest_log"])
        ):
            return SkillResult("needs_replan", "The search no longer matches current observations.")
        if not char["alive"] or char.get("in_combat") or snapshot.get("transport"):
            return SkillResult("needs_replan", "Search interrupted by combat, death or transit.")
        if state.target_kind in ("any", "area") and in_area(char, name):
            return SkillResult("done", "Search area reached.")
        if self._remember_sighting(snapshot, name, state):
            return SkillResult("done", "Search target is now observed. Approach it by name.")
        return None

    def _remember_sighting(self, snapshot, name, state):
        unit = search_contact(snapshot, name, state.target_kind)
        if unit is None:
            return False
        if unit.get("position") and xyz(unit["position"]) != state.sighting:
            state.sighting = xyz(unit["position"])
            self.exploration.save()
        return True

    async def _local_leg(self, ctx, key, destination, state, points):
        samples = []
        stop = None
        result = None

        started_with_dot = self.hierarchical_search and dot_location(
            ctx.snapshot(radius=None), key[2]
        )

        def inspect(_route):
            nonlocal stop
            snapshot = self.player.snapshot(radius=None)
            stop = self._local_stop(snapshot, key, state)
            if stop:
                return stop.reason
            if self.hierarchical_search and not started_with_dot and dot_location(snapshot, key[2]):
                stop = SkillResult(
                    "done",
                    "Target appeared on the minimap. Continue search to approach the marker.",
                )
                return stop.reason
            position = xyz(snapshot["character"]["position"])
            if not samples or math.dist(position, samples[-1]) >= 20:
                samples.append(position)
            return None

        self.checking = True
        try:
            # Keep movement on the scheduler's owning task. This guard composes
            # with route telemetry and can stop mid-leg on first sighting.
            with guard_route(inspect):
                result = await ctx.action("move_to", *destination, max_yards=MAX_LEG)
        finally:
            snapshot = ctx.snapshot(radius=None)
            self.observe(snapshot)
            self.checking = False
            char = snapshot["character"]
            if char.get("position") and char.get("map_id") == key[0] and not stop:
                samples.append(xyz(char["position"]))
            new_ground = False
            if samples and not (stop and stop.status == "done"):
                try:
                    new_ground = await self.exploration.finish(
                        state,
                        destination,
                        points,
                        samples,
                        blocked=not result or result["result"] != "arrived",
                    )
                except NavigationError:
                    new_ground = None
        stop = stop or self._local_stop(snapshot, key, state)
        if stop:
            return stop
        if new_ground is None:
            return SkillResult("needs_replan", "Could not verify search coverage.")
        if result["result"] == "arrived":
            if not new_ground:
                return SkillResult(
                    "needs_replan",
                    "Crossed previously checked ground. The target remains out of sight.",
                )
            return SkillResult("progress", "Checked new ground. The target remains out of sight.")
        return SkillResult("needs_replan", f"Search interrupted: {result['result']}.")

    async def _check_waypoint(
        self, ctx, key, target, origin, point, ground, image_count, *, local=None
    ):
        guess = {**point, "target": target, "status": "checking"}
        self.guesses[key] = [*self.guesses[key][-7:], guess]
        self.observations(ctx.snapshot(), key[1])
        try:
            if local:
                outcome = await self._local_leg(ctx, key, ground, *local)
            elif point.get("route"):
                outcome = await self._follow_search_route(ctx, point, key, origin, guess)
            else:
                outcome = await self._search(ctx, point, key, origin, ground)
        except BaseException:
            guess["status"] = "interrupted"
            raise
        else:
            guess.update(status=outcome.status, result=outcome.reason)
            return outcome
        finally:
            snapshot = ctx.snapshot(radius=None)
            character = snapshot["character"]
            position = character.get("position")
            destination = guess.get("validated_destination") or ground
            if destination is None:
                destination = (origin[0] + point["north"], origin[1] + point["west"])
            guess.update(
                waypoint_reached=bool(
                    character["map_id"] == key[0]
                    and position
                    and math.dist((*_xy(position), position["z"])[: len(destination)], destination)
                    <= _ROUTE_ARRIVAL_TOLERANCE
                ),
                target_seen=(
                    character["map_id"] == key[0]
                    and search_satisfied(snapshot, key[2], ctx.inputs.get("target_kind", "any"))
                ),
            )
            if local and guess["target_seen"]:
                # An external reaction may have stopped movement before the next heartbeat.
                self._remember_sighting(snapshot, key[2], local[0])
            if self.record:
                self.record("search_waypoint_checked", **guess, player_map_images=image_count)
            self.observations(snapshot, key[1])

    @staticmethod
    def _seen(name, snapshot):
        return search_satisfied(snapshot, name)

    def _visual_waypoints(self, here, origin, bearing, map_id=0):
        if bearing:
            north, west = _COMPASS[bearing]
            angle = math.atan2(north, west)
            groups = ((0, 1, -1), (2, -2, 3, -3, 4))
        else:
            angle = 0
            groups = (range(8),)
        excluded = (
            self.checked[self.active]
            | self.failed[self.active]
            | self.traversed[map_id]
            | {_tile(here)}
        )
        for headings in groups:
            options = []
            for index in headings:
                direction = angle + index * math.pi / 4
                probes = [
                    (here[0] + radius * math.sin(direction), here[1] + radius * math.cos(direction))
                    for radius in ((80,) if bearing else (80, 55, 110))
                ]
                probe = next((point for point in probes if _tile(point) not in excluded), None)
                if probe is None:
                    continue
                x, y = self._offset(probe, origin)
                options.append({"number": len(options) + 1, "north": x, "west": y})
            if options:
                return options
        return []

    async def _project_waypoint(self, ctx, character, point):
        ground = await ctx.action(
            "project_walkable",
            *point,
            character["position"]["z"],
            search=(5, 5, 22),
        )
        if (
            ground is not None
            and math.dist(ground[:2], point) <= 8
            and await ctx.action("can_route_to", ground, max_yards=_ROUTE_MAX_YARDS)
        ):
            return ground
        return None

    async def _reachable_waypoints(self, ctx, character, origin, bearing, key):
        here = _xy(character["position"])
        options, grounds = [], {}
        for direction in dict.fromkeys((bearing, None)):
            for waypoint in self._visual_waypoints(here, origin, direction, character["map_id"]):
                point = (origin[0] + waypoint["north"], origin[1] + waypoint["west"])
                ground = await self._project_waypoint(ctx, character, point)
                if ground is None:
                    self.failed[key].add(_tile(point))
                    continue
                excluded = self.traversed[key[0]] | self.checked[key] | self.failed[key]
                if _tile(ground[:2]) in excluded:
                    continue
                x, y = self._offset(ground[:2], origin)
                if (x, y) not in grounds:
                    grounds[(x, y)] = ground
                    options.append({"north": x, "west": y, "number": len(options) + 1})
            if options:
                break
        return options, grounds

    async def _road_leg(self, here, ground, road_view):
        distance = road_view.get("distance")
        if distance is None or distance > DEFAULT_ROAD_SNAP:
            return None
        north, west = self._offset(ground[:2], here)
        angle = math.atan2(-west, north)
        index = round(angle / (math.pi / 4)) % len(ROUTE_HEADINGS)
        yards = round(math.hypot(north, west))
        if await self.player.preview_search_road(
            -index * math.pi / 4, yards, ground, _ROUTE_ARRIVAL_TOLERANCE
        ):
            return {
                "action": "follow_road_segment",
                "heading": ROUTE_HEADINGS[index],
                "yards": yards,
            }
        return None

    async def _follow_search_route(self, ctx, point, key, origin, guess):
        snapshot = ctx.snapshot(radius=None)
        character = snapshot["character"]
        map_id, quest, name = key
        if (
            character["map_id"] != map_id
            or not character.get("position")
            or not character.get("alive")
            or character.get("in_combat")
            or snapshot.get("transport")
            or (quest is not None and quest not in snapshot["quest_log"])
        ):
            return SkillResult("needs_replan", "Fresh observations interrupted the search route.")
        if self._seen(name, snapshot):
            return SkillResult("done", "Search target is now observed. Approach it by name.")
        destination = (origin[0] + point["north"], origin[1] + point["west"])
        here = _xy(character["position"])
        if not 10 <= math.dist(here, destination) <= _ROUTE_MAX_YARDS:
            return SkillResult("needs_replan", "The selected waypoint is no longer nearby.")
        self.observe(snapshot)
        if _tile(destination) in self.checked[key] | self.failed[key] | self.traversed[map_id]:
            return SkillResult("needs_replan", "Waypoint already checked or blocked.")
        try:
            ground = await self._project_waypoint(ctx, character, destination)
            road = (
                await self._road_leg(here, ground, self.player.nearby_roads(_ROAD_VIEW_YARDS))
                if ground and point["route_id"] == "road"
                else None
            )
        except NavigationError as error:
            return SkillResult("needs_replan", str(error))
        if ground is None:
            self.failed[key].add(_tile(destination))
            return SkillResult("needs_replan", "No complete route to the selected waypoint.")
        if not road and point["route_id"] == "road":
            self.learner.record(
                "search_route_rebuilt",
                target=name,
                route_id="scout",
                reason="Road no longer reaches the waypoint from the current position.",
            )
        step = road or {"action": "scout_to", "destination": ground}
        guess.update(executed_route=[step], validated_destination=ground)
        self.checking = True
        try:
            if road:
                outcome = await ctx.call(
                    SkillRef("follow_road_segment", self.movement_revision),
                    heading=road["heading"],
                    yards=road["yards"],
                )
                reason = outcome.reason
            else:
                receipt = await ctx.action("move_to", *ground, max_yards=_ROUTE_MAX_YARDS)
                reason = receipt.get("reason") or receipt["result"]
            snapshot = ctx.snapshot(radius=None)
            self.observe(snapshot)
            current = snapshot["character"]
            position = current.get("position")
            same_map = current["map_id"] == map_id
            reached = bool(
                same_map
                and position
                and math.dist((*_xy(position), position["z"]), ground) <= _ROUTE_ARRIVAL_TOLERANCE
            )
            self.learner.record(
                "search_route_leg",
                target=name,
                **step,
                status="done" if reached else "needs_replan",
                result=reason,
            )
            if same_map and self._seen(name, snapshot):
                return SkillResult("done", "Search target is now observed. Approach it by name.")
            if reached:
                self.checked[key].add(_tile(destination))
                return SkillResult(
                    "done", "Checked the proposed waypoint. The target remains out of sight."
                )
            return SkillResult(
                "needs_replan", f"Route ended short of the proposed waypoint: {reason}."
            )
        finally:
            self.checking = False

    async def _search(self, ctx, offsets, key, origin, ground):
        snapshot = ctx.snapshot(radius=None)
        char = snapshot["character"]
        map_id, quest, name = key
        if (quest is not None and quest not in snapshot["quest_log"]) or map_id != char["map_id"]:
            return SkillResult("needs_replan", "The search no longer matches current observations.")
        if not char["alive"] or char.get("in_combat") or snapshot.get("transport"):
            return SkillResult("needs_replan", "Cannot move to search while in combat or transit.")
        if self._seen(name, snapshot):
            return SkillResult("done", "Search target is now observed. Approach it by name.")
        point = (origin[0] + offsets["north"], origin[1] + offsets["west"])
        self.observe(snapshot)
        here = _xy(char["position"])
        if not 10 <= math.dist(here, point) <= 170:
            return SkillResult("needs_replan", "Choose a waypoint within 170 yards.")
        if _tile(point) in self.checked[key] | self.failed[key] | self.traversed[map_id]:
            return SkillResult("needs_replan", "Waypoint already checked or blocked.")
        start_map = char["map_id"]
        try:
            if ground is None:
                ground = await self._project_waypoint(ctx, char, point)
        except NavigationError as exc:
            return SkillResult("needs_replan", str(exc))
        if ground is None:
            self.failed[key].add(_tile(point))
            return SkillResult("needs_replan", "No complete route to the waypoint.")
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
        if (
            moved["result"] in {"arrived", "partial"}
            and math.dist(
                _xy(snapshot["character"]["position"]),
                here,
            )
            > 5
        ):
            return SkillResult("progress", "Checked new ground. The target remains out of sight.")
        self.failed[key].add(_tile(point))
        reason = moved.get("reason", moved["result"])
        return SkillResult("needs_replan", f"Waypoint was not reached: {reason}.")
