"""Use a learning-role model to select the next experimental search waypoint."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

from wowswarm.inference import InferenceError, ModelBackend
from wowswarm.inference.admission import AdmissionQueueFull, InferenceAdmission

WAYPOINT_SCHEMA = {
    "type": "object",
    "properties": {
        "north": {"type": "integer", "minimum": -1000, "maximum": 1000},
        "west": {"type": "integer", "minimum": -1000, "maximum": 1000},
    },
    "required": ["north", "west"],
    "additionalProperties": False,
}
ROUTE_HEADINGS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
_ROUTE_LIMITS = {"follow_road": (20, 70), "scout": (10, 70)}
VISION_WAYPOINT_SCHEMA = {
    "type": "object",
    "properties": {
        "waypoint": {"type": "integer", "minimum": 1, "maximum": 8},
        "route": {
            "type": "array",
            "minItems": 1,
            "maxItems": 2,
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(_ROUTE_LIMITS)},
                    "heading": {"type": "string", "enum": list(ROUTE_HEADINGS)},
                    "yards": {"type": "integer", "minimum": 10, "maximum": 70},
                },
                "required": ["action", "heading", "yards"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["waypoint", "route"],
    "additionalProperties": False,
}


def _route_to_waypoint(reply, coverage):
    options = coverage["waypoints"]
    number = reply.get("waypoint") if isinstance(reply, dict) else None
    if type(number) is not int or not 1 <= number <= len(options):
        raise ValueError("Search learner did not pick a waypoint shown on the map.")
    route = reply.get("route")
    if not isinstance(route, list) or not 1 <= len(route) <= 2:
        raise ValueError("Search learner did not supply a route of one or two skill calls.")
    for leg in route:
        if not (
            isinstance(leg, dict)
            and leg.keys() == {"action", "heading", "yards"}
            and isinstance(leg["action"], str)
            and leg["action"] in _ROUTE_LIMITS
            and leg["heading"] in ROUTE_HEADINGS
            and type(leg["yards"]) is int
        ):
            raise ValueError("Search learner supplied a skill or input outside the route schema.")
        minimum, maximum = _ROUTE_LIMITS[leg["action"]]
        if not minimum <= leg["yards"] <= maximum:
            raise ValueError("Search learner supplied a distance outside the skill's range.")
    option = options[number - 1]
    return {"north": option["north"], "west": option["west"], "route": route}


class SearchLearner:
    def __init__(
        self,
        backend: ModelBackend,
        record: Callable,
        *,
        player_view: bool = False,
        admission: InferenceAdmission | None = None,
        agent: str = "",
    ):
        self.backend = backend
        self.record = record
        self.player_view = player_view
        self.admission = admission
        self.agent = agent

    async def propose(self, target, coverage, images=()):
        instructions = (
            "Choose one waypoint to test where an unseen World of Warcraft target could be. "
            "Return only north and west integer yard offsets from the fixed clue origin. "
            "Aim to move 70 to 110 yards from player_north_west. "
            "The straight-line distance from the player must be at most 170 yards. "
        )
        content = json.dumps({"target": target, **coverage})
        if self.player_view:
            instructions = (
                "Pick a numbered reachable waypoint and give one or two skill calls "
                "from the player position to that waypoint. Return only JSON with waypoint "
                "and route. Each route entry has action, heading and yards. "
                "Use follow_road for 20–70 yards when you are near a road leading in the chosen "
                "direction, or scout for 10–70 yards to reach ground off the road. "
                "Use the selected waypoint's relative_to_player_north_west pair. "
                "Positive numbers are north and west, negative numbers south and east. "
                "Copy the selected waypoint's suggested_scout_route if there is no clearer "
                "road approach. A waypoint 80 yards west takes two 40-yard scout calls west. "
                "Headings are N, NE, E, SE, S, SW, W, NW. Each leg starts where the previous "
                "one ends. Coordinates and distances are in yards. "
                "Use the images when available. Cyan cells mark traversed ground. Magenta lines "
                "mark observed roads. Prefer a visible point of interest in an unchecked area. "
                "Use location and direction clues in the quest objective and description. "
                "Use the known landmarks to orient the route. "
                "Follow a road when the clue names one. "
                "Maps are north up and west left. The local map shows the numbered waypoints. "
                "Use the full zone map to find landmarks beyond the local crop and use the "
                "continent map for wider context."
            )
            content = [{"type": "text", "text": content}]
            for bounds, url in images:
                content.extend(
                    [
                        {"type": "text", "text": json.dumps(bounds)},
                        {"type": "image_url", "image_url": {"url": url}},
                    ]
                )
        else:
            instructions += (
                "Use the quest text, masked coverage maps, and previous unsuccessful guesses. "
                "Continue following an observed road when the clue names a road, including bends. "
                "When next_waypoint_source is road, choose one of next_waypoints and copy both "
                "offsets exactly. These are unchecked places to look. "
                "When the source is probe, consider the suggestions or choose another place "
                "using the clue, maps, and previous guesses."
            )
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": content},
        ]
        started = time.monotonic()
        queue_seconds = 0.0

        async def infer():
            async with asyncio.timeout(90 if self.player_view else 40):
                return await self.backend.complete(
                    messages, max_tokens=256 if self.player_view else 100
                )

        try:
            for attempt in range(2 if self.player_view else 1):
                if self.admission is None:
                    reply = await infer()
                else:
                    async with self.admission.lease(
                        self.agent,
                        planner=False,
                        lane="map_search",
                    ) as slot:
                        queue_seconds += slot.queue_seconds
                        self.record(
                            "inference_admitted",
                            role="map_search",
                            queue_seconds=slot.queue_seconds,
                        )
                        reply = await slot.run(infer)
                try:
                    guess = json.loads(reply.content)
                    if self.player_view:
                        guess = _route_to_waypoint(guess, coverage)
                    elif (
                        not isinstance(guess, dict)
                        or guess.keys() != {"north", "west"}
                        or any(
                            type(value) is not int or not -1000 <= value <= 1000
                            for value in guess.values()
                        )
                    ):
                        raise ValueError("Search learner did not return two valid waypoint offsets")
                    break
                except ValueError as error:
                    if not self.player_view:
                        raise
                    self.record(
                        "search_route_rejected",
                        target=target,
                        reason=str(error),
                        draft=reply.content[:600],
                    )
                    if attempt:
                        raise
                    messages[0]["content"] = (
                        f"{instructions} Your previous route was rejected: {error} "
                        "Return a corrected waypoint and route."
                    )
            self.record(
                "search_waypoint_proposed",
                target=target,
                model=reply.model,
                player_map_images=len(images),
                **guess,
            )
            return guess
        finally:
            self.record(
                "search_learner_call",
                target=target,
                player_map_images=len(images),
                queue_seconds=round(queue_seconds, 3),
                duration_seconds=round(time.monotonic() - started, 3),
            )


@dataclass(frozen=True, slots=True)
class WaypointPublication:
    key: tuple[int, int | None, str]
    target: str
    origin: tuple[float, float]
    point: dict | None
    image_count: int
    expires: float
    error: str | None = None
    start: tuple[float, float] | None = None


class WaypointLearning:
    """Run one observation-only waypoint request at a time."""

    def __init__(self, learner: SearchLearner):
        self.learner = learner
        self.task: asyncio.Task | None = None
        self.pending: str | None = None
        self.published: WaypointPublication | None = None
        self.notify: Callable[[WaypointPublication], None] | None = None

    @asynccontextmanager
    async def run(self):
        try:
            yield
        finally:
            if self.task is not None:
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
            self.published = None

    def submit(
        self,
        key,
        target,
        origin,
        evidence,
        render: Callable[[], Awaitable[list]],
    ) -> None:
        self.pending = target
        self.published = None
        self.learner.record("search_learning_queued", target=target)
        self.task = asyncio.create_task(
            self._learn(key, target, origin, evidence, render),
            name="learn-search-waypoint",
        )

    async def _learn(self, key, target, origin, evidence, render) -> None:
        images = []
        error = None
        point = None
        try:
            async with asyncio.timeout(300):
                images = await render()
                while True:
                    try:
                        point = await self.learner.propose(target, evidence, images)
                    except AdmissionQueueFull:
                        await asyncio.sleep(2)
                    else:
                        break
        except (ValueError, TimeoutError, InferenceError) as exc:
            error = str(exc) or "Search learning timed out."
        finally:
            self.pending = None
        publication = WaypointPublication(
            key,
            target,
            origin,
            point,
            len(images),
            time.monotonic() + 180,
            error,
            tuple(origin[i] + offset for i, offset in enumerate(evidence["player_north_west"]))
            if "player_north_west" in evidence
            else None,
        )
        self.published = publication
        self.learner.record(
            "search_waypoint_published" if point is not None else "search_learning_failed",
            target=target,
            player_map_images=len(images),
            **(point or {"reason": error}),
        )
        if self.notify is not None:
            self.notify(publication)
