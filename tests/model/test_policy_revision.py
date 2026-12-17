"""Live model evaluation of inspecting, repairing, saving and reusing a policy."""

import asyncio
import json
import os
import time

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
REPAIR_GOAL = (
    "First call inspect_policy to read the unsaved failed policy from the previous attempt. "
    f"Then use revise_policy to fix the failed call so it sends {FIRST!r} to nearby players, "
    "and save the working policy as a skill named patrol_report with one parameter named message."
)
REUSE_GOAL = (
    f"Use the saved skill patrol_report via run_skill to send {SECOND!r} to nearby players. "
    "Do not rewrite or revise the policy."
)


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
        backend = OpenAICompatibleBackend(InferenceSettings.from_env())

        def heard():
            return [
                event["message"]
                for event in listener.journal.query(["chat"])
                if event.get("chat_type") == "say" and event.get("sender") == speaker.character.name
            ]

        def sent():
            return [event["message"] for event in speaker.journal.query(["said"])]

        async def wait_for_heard(expected):
            deadline = time.monotonic() + 5.0
            while heard() != expected and time.monotonic() < deadline:
                await asyncio.sleep(0.05)

        try:
            seed = AgentRunner(speaker, _BrokenPolicy(), memory, goal=REPAIR_GOAL)
            first = await seed.run(max_model_calls=1)
            assert first.last_report["reason"] == "error"
            assert memory.list_skills() == []

            repair = AgentRunner(speaker, backend, memory, goal=REPAIR_GOAL)
            repair_result = await repair.run(
                max_model_calls=4,
                stop_when=lambda: FIRST in sent() and memory.get_skill("patrol_report") is not None,
            )
            await wait_for_heard([FIRST])
            assert heard() == [FIRST], (repair_result, memory.recent_episodes())
            repaired = memory.get_skill("patrol_report")
            assert repaired is not None and repaired["successes"] == 1

            # Reopen the same memory as a fresh controller to verify persisted reuse.
            memory.close()
            memory = AgentMemory(tmp_path, agent_id=speaker.character.name)
            reuse = AgentRunner(speaker, backend, memory, goal=REUSE_GOAL)
            reuse_result = await reuse.run(
                max_model_calls=4,
                stop_when=lambda: (
                    SECOND in sent()
                    and any(
                        event.get("name") == "patrol_report"
                        for event in speaker.journal.query(["skill_used"])
                    )
                ),
            )
            await wait_for_heard([FIRST, SECOND])
            assert heard() == [FIRST, SECOND], (reuse_result, memory.recent_episodes())

            episodes = memory.recent_episodes()
            revised = next(e for e in episodes if e["report"]["execution"]["revises_turn"] == 1)
            reused = next(
                e for e in episodes if e["report"]["execution"]["skill"] == "patrol_report"
            )
            assert revised["report"]["progress"]["changes"] == ["communication"]
            assert revised["report"]["execution"]["saved_skill"] == "patrol_report"
            assert reused["report"]["progress"]["changes"] == ["communication"]
            assert speaker.journal.query(["policy_inspected"])[0]["turn"] == 1
            assert speaker.journal.query(["skill_used"])[-1]["success"] is True
            assert memory.get_skill("patrol_report")["successes"] == 2
            print(f"Speaker journal: {speaker.journal.path}")
            print(f"Listener journal: {listener.journal.path}")
        finally:
            memory.close()

    world(scenario, timeout=430)
