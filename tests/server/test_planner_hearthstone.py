"""Verify a planner discovers its Hearthstone without naming the item in the goal."""

import json
import math
import os
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_real_planner_discovers_and_confirms_hearthstone(world, tmp_path):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER to use the real planner")

    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)
        home = player.snapshot()["home"]
        point = home["position"]
        destination = tuple(point[axis] for axis in ("x", "y", "z"))
        ground = await player.project_walkable(point["x"] + 65, point["y"], point["z"])
        assert ground
        moved = await client.move_to(*ground)
        assert moved["result"] == "arrived", moved
        cursor = client.journal.sequence
        offers = []

        def verified():
            for event in player.events(("teleported",), after=cursor):
                position = tuple(event["position"][axis] for axis in ("x", "y", "z"))
                if event["map"] == home["map_id"] and math.dist(position, destination) <= 5:
                    return "Server confirmed return to bound home"
            return None

        class ObservePrompt:
            async def complete(self, messages, *, max_tokens=None):
                prompt = json.loads(messages[-1]["content"])
                offer = prompt.get("task_observations", {}).get("home_travel")
                if offer:
                    offers.append(offer)
                return await model.complete(messages, max_tokens=max_tokens)

        model = OpenAICompatibleBackend(
            InferenceSettings.from_env(),
            response_schema=lambda: baseline.response_schema,
        )
        count_chat_tokens = QwenChatTokens(tokenizer)

        def count_with_template_headroom(messages):
            return count_chat_tokens(messages) + 16

        baseline = QuestBaseline(
            player,
            ObservePrompt(),
            count_with_template_headroom,
            tmp_path / "agent",
            "Return to your bound home by using a carried item that can take you there. "
            "Confirm that you arrived.",
            completion_check=verified,
            dreaming=False,
        )
        await baseline.run(max_decisions=8)
        assert verified()
        assert offers and offers[0]["item"] == "Hearthstone"
        assert offers[0]["call"]["action"] == "use"
        rows = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        use = next(row for row in rows if row["kind"] == "step" and row["action"] == "use")
        assert use["args"]["item"].casefold() == "hearthstone", use
        assert use["status"] == "done" and use["result"] == "Hearthstone teleport confirmed", use
        report = {"observed_option": offers[0], "use": use, "server_confirmed_arrival": True}
        if output := os.environ.get("WOWSWARM_HEARTHSTONE_REPORT"):
            write_report(report, Path(output))
        print(json.dumps(report))

    world(scenario, timeout=95)
