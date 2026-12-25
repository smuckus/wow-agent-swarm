"""Replay an unsupported pursuit in front of a real, unaccepted quest offer."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from test_m2_quests import approach_visible_npc, northshire_delivery

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI
from wowswarm.runtime.intentions import IntentionStore

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.mark.parametrize("local_models", [False, True], ids=["baseline", "forecasts"])
def test_real_planner_revisits_an_unsupported_intention(
    world, eventually, saveall, tmp_path, monkeypatch, local_models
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
        # Recreate the mistaken belief, without suggesting which action corrects it.
        IntentionStore(state / "intention.sqlite", snapshot["character"]["guid"]).replace(
            {
                "objective": "Get credit for defeating Kobold Vermin",
                "prerequisites": [{"path": ["quest_log", "7"], "op": "present"}],
                "progress": {"event": "quest_kill", "match": {"quest_id": 7}},
                "reconsider_when": [],
                "fallback": "Reassess the current objective.",
            },
            snapshot,
        )
        settings = InferenceSettings.from_env()
        baseline = QuestBaseline(
            player,
            OpenAICompatibleBackend(settings, response_schema=lambda: baseline.response_schema),
            QwenChatTokens(Path(tokenizer)),
            state,
            "Make progress on Kobold Camp Cleanup.",
            survival=True,
            local_models=local_models,
            learn_encounters=local_models,
            use_experience=local_models,
            dreaming=False,
            completion_check=lambda: "Observed acceptance" if 7 in client.quest_log else None,
        )
        await baseline.run(max_decisions=8)
        rows = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        messages = next(r["messages"] for r in rows if r["kind"] == "planner_input")
        context = json.loads(messages[-1]["content"])
        assert context["task_observations"]["current_intention"]["status"] == "reconsider"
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

    world(scenario, timeout=240)
