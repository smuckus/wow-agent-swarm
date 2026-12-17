"""Tier 2: one real local model completes and verifies a starting-zone quest."""

import asyncio
import os

import pytest

from wowswarm.agent import (
    AgentMemory,
    AgentRunner,
    InferenceSettings,
    OpenAICompatibleBackend,
)

pytestmark = [pytest.mark.server, pytest.mark.model]


@pytest.mark.skipif(
    os.environ.get("WOWSWARM_RUN_MODEL_EVALS") != "1",
    reason="real-model evals are disabled; set WOWSWARM_RUN_MODEL_EVALS=1",
)
def test_local_model_completes_a_starting_zone_quest(world, tmp_path, gm, eventually):
    calls = int(os.environ.get("WOWSWARM_MODEL_EVAL_CALLS", "30"))
    settings = InferenceSettings.from_env()

    async def scenario(new_client):
        backend = OpenAICompatibleBackend(settings)
        # A dead/unconfigured server must fail the explicitly enabled eval, rather
        # than letting the agent sit in its normal R18 retry loop.
        await backend.complete([{"role": "user", "content": "Reply with the single word ready."}])
        client = await new_client()
        memory = AgentMemory(tmp_path, agent_id=client.character.name)
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest in your starting zone.",
        )
        result = await runner.run(
            max_model_calls=calls,
            # This observer sees only the agent's own client journal. It bounds a
            # successful run without giving the controller database knowledge.
            stop_when=lambda: any(
                event.get("quest_id") == 783 for event in client.journal.query(["quest_rewarded"])
            ),
        )
        assert result.reason in ("model_finished", "stop_condition"), result

        # The model's finish claim is not the measurement. VMaNGOS must show the
        # rewarded quest and real XP for this disposable character.
        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.rewarded, c.xp FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest = 783",
            client.character.name,
            check=lambda rows: bool(rows) and rows[0]["rewarded"] == 1 and rows[0]["xp"] > 0,
            timeout=20,
            before=lambda: gm.execute("saveall"),
        )
        assert rows[0]["rewarded"] == 1
        assert client.journal.query(["quest_rewarded"])
        assert not client.journal.query(["unparsed", "client_error"])
        memory.close()

    world(scenario, timeout=900)
