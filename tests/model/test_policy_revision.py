"""Live model evaluation of inspecting, repairing, saving and reusing a policy."""

import json
import os

import pytest

from wowswarm.agent.backend import InferenceSettings, ModelReply, OpenAICompatibleBackend
from wowswarm.agent.controller import AgentRunner
from wowswarm.agent.memory import AgentMemory

pytestmark = [
    pytest.mark.server,
    pytest.mark.model,
    pytest.mark.skipif(
        os.environ.get("WOWSWARM_RUN_MODEL_EVALS") != "1",
        reason="real-model evals are disabled; set WOWSWARM_RUN_MODEL_EVALS=1",
    ),
]

FIRST = "Ready for patrol."
SECOND = "Patrol complete."


class _BrokenPolicy:
    async def complete(self, messages):
        return ModelReply(
            json.dumps(
                {
                    "action": "run_policy",
                    "intent": "Report readiness to the nearby player",
                    "policy": (
                        "async def policy(g, message):\n    return await g.say_message(message)\n"
                    ),
                    "params": {"message": FIRST},
                }
            )
        )


def test_local_model_repairs_and_reuses_its_last_policy(world, tmp_path):
    async def scenario(new_client):
        speaker = await new_client(race="orc")
        listener = await new_client(race="orc")
        memory = AgentMemory(tmp_path, agent_id=speaker.character.name)
        goal = (
            f"Send exactly {FIRST!r}, then {SECOND!r} as separate /say messages. "
            "Your last policy is an unsaved attempt at the first message. Use inspect_policy "
            "to read it, then revise_policy to fix the failed call and save the working policy "
            "as a skill named patrol_report, with one parameter named message. "
            "After the first message is sent, use run_skill with that skill and the second "
            "message. The goal is complete when both messages have been sent using these steps."
        )

        def heard():
            return [
                event["message"]
                for event in listener.journal.query(["chat"])
                if event.get("chat_type") == "say" and event.get("sender") == speaker.character.name
            ]

        try:
            seed = AgentRunner(speaker, _BrokenPolicy(), memory, goal=goal)
            first = await seed.run(max_model_calls=1)
            assert first.last_report["reason"] == "error"
            assert memory.list_skills() == []
            runner = AgentRunner(
                speaker, OpenAICompatibleBackend(InferenceSettings.from_env()), memory, goal=goal
            )
            result = await runner.run(
                max_model_calls=6,
                stop_when=lambda: {FIRST, SECOND}.issubset(heard()),
            )
            assert heard() == [FIRST, SECOND], (result, memory.recent_episodes())
            episodes = memory.recent_episodes()
            revised = next(e for e in episodes if e["report"]["execution"]["revises_turn"] == 1)
            reused = next(
                e for e in episodes if e["report"]["execution"]["skill"] == "patrol_report"
            )
            assert revised["report"]["progress"]["changes"] == ["communication"]
            assert reused["report"]["progress"]["changes"] == ["communication"]
            assert speaker.journal.query(["policy_inspected"])[0]["turn"] == 1
            assert speaker.journal.query(["skill_used"])[-1]["success"] is True
            assert memory.get_skill("patrol_report")["successes"] == 2
            print(f"Speaker journal: {speaker.journal.path}")
            print(f"Listener journal: {listener.journal.path}")
        finally:
            memory.close()

    world(scenario, timeout=430)
