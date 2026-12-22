"""Use a learning-role model to select the next experimental search waypoint."""

import asyncio
import json
import time
from collections.abc import Callable

from wowswarm.inference import ModelBackend

WAYPOINT_SCHEMA = {
    "type": "object",
    "properties": {
        "north": {"type": "integer", "minimum": -1000, "maximum": 1000},
        "west": {"type": "integer", "minimum": -1000, "maximum": 1000},
    },
    "required": ["north", "west"],
    "additionalProperties": False,
}


class SearchLearner:
    def __init__(self, backend: ModelBackend, record: Callable):
        self.backend = backend
        self.record = record

    async def propose(self, target, coverage):
        messages = [
            {"role": "system", "content": (
                "Choose one waypoint to test where an unseen World of Warcraft target could be. "
                "Return only north and west integer yard offsets from the fixed clue origin. "
                "Use the quest clue, masked coverage maps, and previous unsuccessful guesses. "
                "Continue following an observed road when the clue names a road, including bends. "
                "When next_waypoint_source is road, choose one of next_waypoints and copy both "
                "offsets exactly. These are unchecked places to look. "
                "When the source is probe, consider the suggestions or choose another place "
                "using the clue, maps, and previous guesses. "
                "Remain within 170 yards of player_north_west."
            )},
            {"role": "user", "content": json.dumps({"target": target, **coverage})},
        ]
        started = time.monotonic()
        try:
            async with asyncio.timeout(40):
                reply = await self.backend.complete(messages, max_tokens=100)
            guess = json.loads(reply.content)
            if not isinstance(guess, dict) or guess.keys() != {"north", "west"} or any(
                type(value) is not int or not -1000 <= value <= 1000 for value in guess.values()
            ):
                raise ValueError("Search learner did not return two valid waypoint offsets")
            return guess
        finally:
            self.record("search_learner_call", target=target,
                        duration_seconds=round(time.monotonic() - started, 3))
