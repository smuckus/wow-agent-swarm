import asyncio
import json
from types import SimpleNamespace

import pytest

from wowswarm.client.journal import Journal
from wowswarm.evaluation.quest_baseline import (
    BUILTIN_SKILL_REVISION,
    AuditedBackend,
    PlannerDecision,
    QuestBaseline,
    TrialTracker,
    decision,
)
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.inference import ModelReply
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry, SkillRef, SkillResult


def test_decision_uses_skill_refs_and_accepts_legacy_action_shape():
    assert decision(
        '{"skill":{"name":"goto","revision":"2"},"inputs":{"target":"Hana\'zua"},'
        '"reason":"return to the quest giver"}'
    ) == PlannerDecision(
        "skill",
        SkillRef("goto", "2"),
        {"target": "Hana'zua"},
        "return to the quest giver",
    )
    assert decision(
        '{"action":"accept","args":{"quest":790},"reason":"take the bounty"}'
    ) == PlannerDecision(
        "skill",
        SkillRef("accept", "latest"),
        {"quest": 790},
        "take the bounty",
    )
    assert decision(
        '{"action":"describe_skill","skill":{"name":"turn_in","revision":"2"},'
        '"reason":"check reward inputs"}'
    ) == PlannerDecision(
        "describe_skill",
        SkillRef("turn_in", "2"),
        reason="check reward inputs",
    )
    assert decision(
        '{"skill":{"name":"describe_skill","revision":"2"},'
        '"inputs":{"skill":{"name":"talk","revision":"2"}},"reason":"inspect"}'
    ) == PlannerDecision(
        "describe_skill",
        SkillRef("talk", "2"),
        reason="inspect",
    )
    assert decision('{"action":"finish","reason":"level 20 reached"}') == PlannerDecision(
        "finish", reason="level 20 reached"
    )
    assert decision(
        '{"skill":"scout@2","inputs":{"heading":"N","yards":20},"reason":"explore"}'
    ).skill == SkillRef("scout", "2")

    for content in (
        '{"action":"accept","args":{"quest":790},"quest":790,"reason":"duplicate"}',
        '{"action":"finish","reason":false}',
        '{"skill":{"name":"goto"},"inputs":[],"reason":"bad inputs"}',
        '{"skill":{"name":"goto"},"action":"goto","reason":"duplicate"}',
    ):
        with pytest.raises(ValueError):
            decision(content)

    stripped = decision(
        '{"skill":{"name":"scout","revision":"3"},'
        '"inputs":{"heading":"N","yards":30,"_step":"runtime-only"},"reason":"explore"}'
    )
    assert stripped.inputs == {"heading": "N", "yards": 30}


def test_skill_results_bind_by_active_step_without_planner_input():
    async def scenario():
        baseline = QuestBaseline.__new__(QuestBaseline)
        baseline.results = {}
        baseline._active_step_id = "current-step"

        async def run(_context):
            return SkillResult("done", "finished")

        skill = baseline._bind("scout", run)({"heading": "N", "yards": 30})
        result = await skill.run(SimpleNamespace(inputs={"heading": "N", "yards": 30}))
        assert result == SkillResult("done", "finished")
        assert baseline.results == {"current-step": result}

    asyncio.run(scenario())


def test_catalog_describes_validates_and_runs_the_selected_revision(tmp_path):
    async def scenario():
        journal = Journal()
        quest_reads = []
        revision = BUILTIN_SKILL_REVISION

        async def sync():
            pass

        async def quest_info(quest):
            quest_reads.append(quest)
            return {"result": "read"}

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=sync,
                quest_info=quest_info,
            )
        )
        player.snapshot = lambda **_options: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "state_version": journal.state_version,
            "event_sequence": journal.sequence,
            "quest_log": {},
            "quests": {},
            "dialog": None,
            "nearby": [],
            "spellbook": [],
        }

        read = {"name": "read", "revision": revision}
        replies = iter(
            (
                {"action": "describe_skill", "skill": read},
                {"skill": {**read, "revision": "missing"}, "inputs": {"quest": 790}},
                {"skill": read, "inputs": {"quest": 0}},
                {"skill": "equip", "inputs": {"item": 25, "slot": 19}},
                {"skill": read, "inputs": {"quest": 790}},
                {"action": "finish"},
            )
        )
        contexts = []

        class Backend:
            async def complete(self, messages, **_options):
                contexts.append(json.loads(messages[1]["content"]))
                return ModelReply(json.dumps(next(replies)), model="test")

        def count_tokens(messages):
            return sum(len(message["content"]) for message in messages) // 4

        baseline = QuestBaseline(player, Backend(), count_tokens, tmp_path, "Read a quest")
        await baseline.run(max_decisions=6)

        assert quest_reads == [790]
        cards = {card["name"]: card for card in contexts[0]["available_skills"]}
        assert {
            "search",
            "travel",
            "loot",
            "use",
            "fight",
            "rest",
            "equip",
            "repair",
        } <= cards.keys()
        assert cards["read"]["revision"] == revision
        described = contexts[1]["task_observations"]["described_skill"]
        assert described["revision"] == revision
        assert described["inputs"]["quest"]["minimum"] == 1
        assert contexts[-1]["plan"]["step"] is None
        assert baseline.library.metrics(SkillRef("read", revision)).successes == 1
        assert baseline.report()["invalid_actions"] == 3

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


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
