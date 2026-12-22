"""Measure map-guided search on a normal, unseen quest recipient."""

import asyncio
import base64
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_m2_quests import approach_visible_npc
from test_phase3_quest_experience import saved_result

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_experience import QuestExperienceBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.perception.player_map import player_map_inputs
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry
from wowswarm.runtime.search_learning import WAYPOINT_SCHEMA

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

QUEST = 233
TITLE = "Coldridge Valley Mail Delivery"
RECIPIENT = "Talin Keeneye"
LIMIT = 240


def test_coldridge_map_search(world, settings, tmp_path, eventually, saveall, monkeypatch):
    if os.environ.get("WOWSWARM_PHASE3_SCORE") != "1":
        pytest.skip("set WOWSWARM_PHASE3_SCORE=1 for the real-model comparison")
    inference = replace(InferenceSettings.from_env(), temperature=0)
    vision_model = os.environ.get("WOWSWARM_SEARCH_VISION_MODEL")
    search_inference = replace(
        inference, model=vision_model, reasoning_effort="none",
        base_url=os.environ.get("WOWSWARM_SEARCH_VISION_URL", inference.base_url),
    ) if vision_model else inference
    tokenizer = QwenChatTokens(Path(os.environ["WOWSWARM_BENCHMARK_TOKENIZER"]))
    report = Path(os.environ.get("WOWSWARM_PHASE3_REPORT", tmp_path / "comparison.json"))
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")

    async def setup(new_client):
        client = await new_client(race="dwarf", class_="hunter")
        player = PlayerAPI(client)
        sten = await approach_visible_npc(player, "Sten Stoutarm")
        assert (await player.talk_to(sten))["result"] == "opened"
        await player.quest_info(QUEST)
        accepted = await player.accept_quest(sten, QUEST)
        assert accepted["result"] == "accepted", accepted
        start = player.snapshot(radius=None)
        assert QUEST in start["quest_log"]
        assert "west down the road" in start["quests"][QUEST]["details"]
        assert RECIPIENT not in {unit.get("name") for unit in start["nearby"]}
        assert not any(
            row.get("name") == RECIPIENT for row in player.events(("appeared", "identified"))
        )
        verified = await saved_result(eventually, saveall, client.guid, QUEST, rewarded=False)
        return client, player, start, verified

    async def arm(prepared, role):
        client, player, start, verified = prepared
        cursor = start["event_sequence"]
        state = report.parent / role
        if role == "map_guided" and vision_model:
            giver = next(row["giver_position"] for row in player.events(("quest_accepted",))
                         if row["quest_id"] == QUEST)
            images = player_map_inputs(
                start["character"], start["explored_area_flags"], (giver["x"], giver["y"]),
            )
            assert images, "Run scripts/server zone-art to extract native player maps."
            state.mkdir(parents=True, exist_ok=True)
            for frame, url in images:
                (state / f"initial-{frame['image']}-input.jpg").write_bytes(
                    base64.b64decode(url.split(",", 1)[1]),
                )
        def complete():
            return "Received Coldridge quest reward" if QUEST in baseline.rewards else None

        async with AgentTelemetry.session(client, settings.dashboard_url) as telemetry:
            baseline = QuestExperienceBaseline(
                player,
                OpenAICompatibleBackend(
                    inference, response_schema=lambda: baseline.response_schema,
                ),
                tokenizer, state, f"Earn the quest reward for {TITLE}.",
                completion_check=complete,
                telemetry=telemetry,
                map_search_backend=(
                    OpenAICompatibleBackend(search_inference, response_schema=WAYPOINT_SCHEMA)
                    if role == "map_guided" else None
                ),
                player_view_search=role == "map_guided" and vision_model is not None,
            )
            started = time.time()
            status = "done"
            try:
                async with asyncio.timeout(LIMIT):
                    await baseline.run(max_decisions=36)
            except TimeoutError:
                status = "timeout"
            except RuntimeError as exc:
                if str(exc) not in {
                    "planner decision budget exhausted", "character death budget exceeded",
                }:
                    raise
                status = str(exc)
            elapsed = time.time() - started
            seen = [
                row for row in player.events(("appeared", "identified"), after=cursor)
                if row.get("name") == RECIPIENT
            ]
            receipts = [
                row for row in player.events(("quest_rewarded",), after=cursor)
                if row.get("quest_id") == QUEST
                and row["event_source"] == "SMSG_QUESTGIVER_QUEST_COMPLETE"
            ]
            after = await saved_result(
                eventually, saveall, client.guid, QUEST, rewarded=bool(receipts),
            )
            assert bool(after["rewarded"]) == bool(receipts)
        audit = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        calls = [row for row in audit if row["kind"] == "model_call"]
        prompts = [
            json.loads(row["messages"][-1]["content"])
            for row in audit if row["kind"] == "planner_input"
        ]
        maps = [p["task_observations"]["search_available"] for p in prompts
                if "search_available" in p.get("task_observations", {})]
        assert not any("search_map" in p.get("task_observations", {}) for p in prompts)
        learner_calls = sum(row["kind"] == "search_learner_call" for row in audit)
        player_map_calls = sum(
            row["kind"] == "search_learner_call" and row.get("player_map_images", 0) > 0
            for row in audit
        )
        output = {
            "role": role, "character": client.character.name, "status": status,
            "elapsed_seconds": round(elapsed, 2),
            "first_sighting_seconds": round(seen[0]["t"] - started, 2) if seen else None,
            "reward_seconds": round(receipts[0]["t"] - started, 2) if receipts else None,
            "server": after, "server_before": verified, "reward_receipt": bool(receipts),
            "planner_calls": len(calls), "planner_seconds": round(
                sum(row["duration_seconds"] for row in calls), 2,
            ),
            "waypoint_steps": [row for row in audit
                               if row["kind"] == "step" and row["action"] == "map_search"],
            "search_available_in_planner": len(maps),
            "learner_calls": learner_calls,
            "player_map_calls": player_map_calls,
        }
        write_report(output, state / "result.json")
        print(json.dumps(output), flush=True)
        return output

    async def scenario(new_client):
        prepared = [await setup(new_client) for _ in range(2)]
        arms = await asyncio.gather(
            arm(prepared[0], "baseline"), arm(prepared[1], "map_guided"),
        )
        write_report({
            "model": inference.model, "temperature": inference.temperature,
            "limit_seconds": LIMIT, "quest": TITLE, "arms": arms,
            "search_model": search_inference.model,
        }, report)
        assert arms[0]["planner_calls"] and arms[1]["planner_calls"]
        assert not arms[0]["learner_calls"]
        assert arms[1]["learner_calls"] and arms[1]["waypoint_steps"]
        if vision_model:
            assert arms[1]["player_map_calls"] == arms[1]["learner_calls"]
        assert arms[1]["first_sighting_seconds"] is not None
        assert arms[1]["server"]["rewarded"] == 1

    world(scenario, timeout=LIMIT + 100)
