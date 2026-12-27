"""Verify planner and composed skill effects against a real quest offer."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from test_m2_quests import approach_visible_npc, northshire_delivery

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI
from wowswarm.runtime import ReactionScheduler

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_real_planner_acceptance_requires_a_receipt(
    world, eventually, saveall, tmp_path, monkeypatch
):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER for real-planner tests")
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")

    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)
        await northshire_delivery(player)
        assert await client.wait_until(lambda: 7 in client.quests)
        mcbride = await approach_visible_npc(player, "Marshal McBride")
        details = await client.quest_details(mcbride, 7)
        assert details["title"] == "Kobold Camp Cleanup"
        await client.quest_info(7)
        snapshot = player.snapshot()
        assert snapshot["quest_log"] == {}
        state = tmp_path / "agent"
        settings = InferenceSettings.from_env()
        baseline = QuestBaseline(
            player,
            OpenAICompatibleBackend(settings, response_schema=lambda: baseline.response_schema),
            QwenChatTokens(Path(tokenizer)),
            state,
            "Make progress on Kobold Camp Cleanup.",
            survival=True,
            predictive_mode="active",
            dreaming=False,
            completion_check=lambda: "Observed acceptance" if 7 in client.quest_log else None,
        )
        await baseline.run(max_decisions=8)
        rows = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        messages = next(r["messages"] for r in rows if r["kind"] == "planner_input")
        context = json.loads(messages[-1]["content"])
        assert "current_intention" not in context["task_observations"]
        assert not any(
            "intention" in json.loads(r["response"]) for r in rows if r["kind"] == "planner"
        )
        assert any(
            e["kind"] == "accepted" and e["status"] == "verified" and e["subject"] == 7
            for r in rows
            if r["kind"] == "step"
            for e in r.get("effects", [])
        )
        assert baseline.predictions.history.total > 0
        assert 7 in client.quest_log
        assert not any(r.get("action") in {"fight", "engage"} for r in rows if r["kind"] == "step")
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.status FROM character_queststatus qs JOIN characters c "
            "ON c.guid=qs.guid WHERE c.name=%s AND qs.quest=7",
            client.character.name,
            check=lambda rows: bool(rows) and rows[0]["status"] > 0,
            before=saveall,
        )

        # After the planner trial, independently exercise a saved composition.
        # Both the parent and the pinned starter must cite the *same* fresh receipt.
        starter = baseline.library.latest("read").ref
        ref = baseline.library.publish_authored(
            {
                "name": "review_assignment",
                "description": "Read a quest by its observed ID.",
                "input_schema": {"assignment": {"type": "integer", "required": True}},
                "effects": [{"kind": "read", "input": "assignment"}],
                "body": [
                    {
                        "call": {
                            "skill": "read",
                            "revision": starter.revision,
                            "inputs": {"quest": {"get": ["inputs", "assignment"]}},
                        }
                    }
                ],
            }
        )
        scheduler = ReactionScheduler(
            player, {"quest_info": player.quest_info}, library=baseline.library
        )
        cursor = player.snapshot()["event_sequence"]
        result = await scheduler.run(ref, assignment=7)
        assert result.status == "done"
        effects = {row["skill"]: row["effects"] for row in scheduler.trace if "effects" in row}
        assert effects[starter.name] == effects[ref.name]
        [receipt] = effects[ref.name]
        assert (
            receipt["status"] == "verified"
            and receipt["subject"] == 7
            and receipt["sequence"] > cursor
        )

    world(scenario, timeout=240)
