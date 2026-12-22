"""Use a learning-role model to select the next experimental search waypoint."""

import asyncio
import json
import time
from collections.abc import Callable

from wowswarm.inference import ModelBackend
from wowswarm.inference.admission import InferenceAdmission

WAYPOINT_SCHEMA = {
    "type": "object",
    "properties": {
        "north": {"type": "integer", "minimum": -1000, "maximum": 1000},
        "west": {"type": "integer", "minimum": -1000, "maximum": 1000},
    },
    "required": ["north", "west"],
    "additionalProperties": False,
}
VISION_WAYPOINT_SCHEMA = {
    "type": "object",
    "properties": {"waypoint": {"type": "integer", "minimum": 1, "maximum": 8}},
    "required": ["waypoint"],
    "additionalProperties": False,
}


class SearchLearner:
    def __init__(
        self, backend: ModelBackend, record: Callable, *, player_view: bool = False,
        admission: InferenceAdmission | None = None, agent: str = "",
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
                "Pick one of the numbered reachable waypoints. "
                "Return only a JSON object with the integer waypoint number. "
                "Use the masked coverage grid and the map when provided. Cyan marks traversed "
                "ground. Prefer a visible point of interest in an unchecked area. "
                "Use location and direction clues in the quest objective and description. "
                "Follow a road when the clue names one. "
                "Maps are north up and west left. The local map shows the numbered waypoints. "
                "Use the full zone map to find landmarks beyond the local crop and use the "
                "continent map for wider context."
            )
            content = [{"type": "text", "text": content}]
            for bounds, url in images:
                content.extend([
                    {"type": "text", "text": json.dumps(bounds)},
                    {"type": "image_url", "image_url": {"url": url}},
                ])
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
                return await self.backend.complete(messages, max_tokens=100)

        try:
            if self.admission is None:
                reply = await infer()
            else:
                async with self.admission.lease(self.agent, planner=False) as slot:
                    queue_seconds = slot.queue_seconds
                    self.record(
                        "inference_admitted", role="map_search", queue_seconds=queue_seconds,
                    )
                    reply = await slot.run(infer)
            guess = json.loads(reply.content)
            if self.player_view:
                number = guess.get("waypoint") if isinstance(guess, dict) else None
                options = coverage["waypoints"]
                if type(number) is not int or not 1 <= number <= len(options):
                    raise ValueError("Search learner did not pick a waypoint shown on the map.")
                option = options[number - 1]
                guess = {"north": option["north"], "west": option["west"]}
            if not isinstance(guess, dict) or guess.keys() != {"north", "west"} or any(
                type(value) is not int or not -1000 <= value <= 1000 for value in guess.values()
            ):
                raise ValueError("Search learner did not return two valid waypoint offsets")
            self.record("search_waypoint_proposed", target=target, model=reply.model,
                        player_map_images=len(images), **guess)
            return guess
        finally:
            self.record("search_learner_call", target=target,
                        player_map_images=len(images),
                        queue_seconds=round(queue_seconds, 3),
                        duration_seconds=round(time.monotonic() - started, 3))
