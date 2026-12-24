"""Confirm a saved dream waypoint and the safe logout path on a disposable character."""

import asyncio
import json
import math
import os
import time

import pytest

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import QwenChatTokens
from wowswarm.player import PlayerAPI
from wowswarm.runtime import WorkPlan, WorkStep
from wowswarm.runtime.dream_cycle import sleep_notice

pytestmark = [pytest.mark.server]


def test_saved_dream_waypoint_is_selectable_and_logs_out_safely(world, eventually, tmp_path):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER for the dream handoff check")

    class NoModel:
        async def complete(self, messages, **kwargs):
            raise AssertionError("The smoke fixture dispatches the saved skill directly")

    async def scenario(new_client):
        client = await new_client(race="human", class_="warrior")
        player = PlayerAPI(client)
        before = player.snapshot()["character"]
        x, y, z = (before["position"][axis] for axis in "xyz")
        target = None
        for dx, dy in ((30, 0), (-30, 0), (0, 30), (0, -30)):
            point = await player.project_walkable(x + dx, y + dy, z)
            if point and await player.can_route_to(point):
                target = point
                break
        assert target is not None
        directory = tmp_path / "dream"
        directory.mkdir()
        (directory / "dream-report.json").write_text(
            json.dumps(
                {
                    "status": "complete",
                    "proposals": [
                        {
                            "kind": "waypoint",
                            "when": "Explore nearby",
                            "change": "Try this point",
                            "verify": "Arrive",
                            "evidence": ["J1", "P1"],
                            "waypoint": {
                                "map_id": before["map_id"],
                                "x": target[0],
                                "y": target[1],
                            },
                        }
                    ],
                }
            )
        )
        baseline = QuestBaseline(
            player,
            NoModel(),
            QwenChatTokens(tokenizer),
            directory,
            "Explore the area",
            dreaming=True,
        )
        assert baseline.learning is None and baseline.search_map is None
        sleep_notice(directory, time.time() + 300)
        state = baseline._supplement(player.snapshot())
        assert 0 < state["upcoming_sleep"]["seconds_until_logout"] <= 300
        [proposal] = state["dream_proposals"]
        assert proposal["advice_id"].startswith("advice-")
        ref = baseline.library.latest("scout_waypoint").ref
        step = WorkStep("dream-point", ref, "observe", {"waypoint": proposal["waypoint_id"]})
        baseline.store.install(baseline.character, WorkPlan("Explore the area", (step,)))
        result = await baseline.runner.advance()
        assert result.last_result is not None and result.last_result.status == "done", result
        changed = player.snapshot()["character"]
        assert math.hypot(changed["position"]["x"] - x, changed["position"]["y"] - y) > 15
        assert changed["alive"] and not changed["in_combat"]
        assert await client.logout(), "server did not acknowledge the normal logout"
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE guid=%s",
            client.guid,
            check=lambda rows: bool(rows) and rows[0]["online"] == 0,
        )

    world(scenario, timeout=150)
