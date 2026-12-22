import asyncio
import json
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.quest_experience import QuestExperience, reflect_on_quest


def test_quest_reflection_persists_a_lesson_with_evidence(tmp_path):
    evidence = [{"action": "turn_in", "args": {"quest": 783}, "result": "rewarded"}]
    lesson = {
        "when": "Turning in an accepted delivery quest.",
        "strategy": "Read the objective for the recipient, then verify the reward.",
        "evidence_steps": [1],
    }

    async def complete(messages, *, max_tokens):
        body = json.loads(messages[-1]["content"])
        assert body == {"server_saved_reward": True, "steps": [{"step": 1, **evidence[0]}]}
        assert max_tokens == 240
        return SimpleNamespace(content=json.dumps(lesson))

    path = tmp_path / "experience.json"
    result = asyncio.run(
        reflect_on_quest(SimpleNamespace(complete=complete), evidence, path, rewarded=True)
    )
    assert json.loads(path.read_text()) == lesson
    assert result.observations() == {key: lesson[key] for key in ("when", "strategy")}


@pytest.mark.parametrize("steps", [[], [0], [2], [True], [1, 1]])
def test_quest_reflection_requires_real_evidence_references(steps):
    with pytest.raises(ValueError, match="evidence"):
        QuestExperience.from_reply(
            json.dumps({
                "when": "Delivery", "strategy": "Read the objective", "evidence_steps": steps,
            }),
            step_count=1,
        )
