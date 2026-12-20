import asyncio

import pytest

from wowswarm.evaluation.quest_baseline import AuditedBackend, TrialTracker, decision
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.inference import ModelReply
from wowswarm.runtime import AgentTelemetry


def test_decision_validates_bounded_quest_actions():
    assert decision(
        '{"action":"goto","target":"Hana\'zua","reason":"return to the quest giver"}'
    ) == ("goto", {"target": "Hana'zua"}, "return to the quest giver")
    assert decision('{"action":"fight","target":"Sarkoth","spell":1752,"reason":"defend"}')[1] == {
        "target": "Sarkoth",
        "spell": 1752,
    }
    assert decision('{"action":"accept","args":{"quest":790},"reason":"take the bounty"}') == (
        "accept",
        {"quest": 790},
        "take the bounty",
    )
    assert decision(
        '{"action":"turn_in","target":"Gornek","quest":804,"reward_index":1,"reason":"choose"}'
    )[1] == {"target": "Gornek", "quest": 804, "choice": 1}

    for content in (
        '{"action":"accept","quest":0,"reason":"bad id"}',
        '{"action":"accept","args":{"quest":790},"quest":790,"reason":"duplicate"}',
        '{"action":"scout","heading":"up","yards":20,"reason":"bad heading"}',
        '{"action":"wait","target":"extra","reason":"unexpected argument"}',
        '{"action":"finish","reason":false}',
    ):
        with pytest.raises(ValueError):
            decision(content)


def test_trial_metrics_survive_a_process_restart(tmp_path):
    first = TrialTracker(tmp_path)
    assert first.begin() == 1
    first.observe({"character": {"alive": True}})
    first.observe({"character": {"alive": False}})
    first.observe({"character": {"alive": False}})
    first.record_rewards({790: {"quest": 790, "xp": 450}})

    restarted = TrialTracker(tmp_path)
    assert restarted.begin() == 2
    restarted.observe({"character": {"alive": True}})
    restarted.finish("both quests rewarded")

    final = TrialTracker(tmp_path)
    assert final.data["runs"] == 2
    assert final.data["deaths"] == 1
    assert final.data["completed"] is True
    assert final.rewards == {790: {"quest": 790, "xp": 450}}
    assert final.data["started_at"] == first.data["started_at"]


def test_turn_in_reuses_an_open_reward_offer_and_honors_reward_choice():
    async def scenario():
        actions = []

        class Context:
            def __init__(self, choice=None):
                self.inputs = {"target": "Hana'zua", "quest": 790}
                if choice is not None:
                    self.inputs["choice"] = choice

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": "0x0000000000000010",
                            "name": "Hana'zua",
                            "type": "creature",
                            "distance": 2.0,
                            "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                        }
                    ],
                    "dialog": {
                        "kind": "offer_reward",
                        "guid": 16,
                        "quest_id": 790,
                        "choice_item_rewards": [{"item": 1}, {"item": 2}],
                    },
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                return {"result": "rewarded", "quest_id": 790}

        skill = QuestSkills({})
        needs_choice = await skill.turn_in(Context())
        assert needs_choice.status == "needs_replan"
        assert actions == []

        rewarded = await skill.turn_in(Context(choice=1))
        assert rewarded.status == "done"
        assert actions == [("choose_reward", 16, 790, 1)]

    asyncio.run(scenario())


def test_audited_streaming_backend_feeds_runtime_llm_telemetry():
    async def scenario():
        records = []

        class Backend:
            settings = type("Settings", (), {"model": "qwen-test"})()

            async def complete_stream(self, _messages, on_delta, *, max_tokens=None):
                assert max_tokens == 50
                on_delta("ready")
                return ModelReply(
                    "ready",
                    model="qwen-test",
                    usage={"prompt_tokens": 20, "completion_tokens": 2},
                    finish_reason="stop",
                )

        telemetry = AgentTelemetry()
        backend = telemetry.wrap_backend(
            AuditedBackend(Backend(), lambda kind, **data: records.append({"kind": kind, **data})),
            kind="planner",
        )
        reply = await backend.complete([{"role": "user", "content": "plan"}], max_tokens=50)
        assert reply.content == "ready"
        assert len(records) == 1
        assert records[0]["kind"] == "model_call"
        assert records[0]["duration_seconds"] >= 0
        assert records[0]["model"] == "qwen-test"
        assert records[0]["usage"] == {"prompt_tokens": 20, "completion_tokens": 2}
        assert records[0]["finish_reason"] == "stop"
        assert telemetry.llm()["active"] is None
        assert telemetry.llm()["recent"][0]["model"] == "qwen-test"
        assert telemetry.llm()["recent"][0]["text"] == "ready"

    asyncio.run(scenario())
