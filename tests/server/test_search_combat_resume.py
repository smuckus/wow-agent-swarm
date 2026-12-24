"""A real planner chooses the combat response and returns to its search."""

import json
import os
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import SEARCH_COMBAT_STOP, QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_real_planner_resumes_search_after_an_aggro_interrupt(world, db, tmp_path):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER to use the real planner")

    async def scenario(new_client):
        def prepare(name):
            with db("characters").cursor() as cursor:
                cursor.execute("UPDATE characters SET level=6 WHERE name=%s", (name,))

        client = await new_client(before_login=prepare)
        player = PlayerAPI(client)
        ground = await player.project_walkable(-9012.0, -264.0, 74)
        assert ground
        setup = await client.move_to(*ground)
        assert setup["result"] == "arrived", setup
        assert not player.snapshot()["character"]["in_combat"]
        cursor = client.journal.sequence
        steps = []

        async def observe_step(step):
            steps.append(step)

        def verified():
            interrupted_target = None
            resolved = False
            for step in steps:
                if step["action"] == "search" and step["result"] == SEARCH_COMBAT_STOP:
                    interrupted_target = step["args"]["target"]
                if interrupted_target and step["action"] in {"fight", "retreat"}:
                    resolved = step["after"]["alive"] and not step["after"]["in_combat"]
                if (
                    resolved
                    and step["action"] == "search"
                    and step["args"]["target"] == interrupted_target
                    and not step["before"]["in_combat"]
                ):
                    return "Search resumed after the planner resolved combat."
            return None

        model = OpenAICompatibleBackend(
            InferenceSettings.from_env(), response_schema=lambda: baseline.response_schema
        )
        baseline = QuestBaseline(
            player,
            model,
            QwenChatTokens(tokenizer),
            tmp_path / "agent",
            'Use search with target "Defias Thug" by name (use a mob tag only if fighting). '
            "If search pauses on hostile contact, choose whether to fight or retreat. "
            'Once combat clears, resume search with target "Defias Thug".',
            observe_step=observe_step,
            completion_check=verified,
            dreaming=False,
        )
        await baseline.run(max_decisions=16)
        assert verified(), steps
        interrupted = next(
            row
            for row in baseline.scheduler.trace
            if row["kind"] == "skill_interrupted" and row["reason"] == SEARCH_COMBAT_STOP
        )
        trigger = client.journal.get(interrupted["trigger_sequence"])
        assert trigger and trigger["kind"] in {"unit_changed", "attack_started"}
        journal = client.journal.query(after=cursor)
        cancelled = next(
            row
            for row in journal
            if row["kind"] == "move_cancelled" and row["sequence"] > trigger["sequence"]
        )
        latency = cancelled["t"] - trigger["t"]
        assert 0 <= latency < 0.75
        assert any(
            row["kind"] == "move_started" and row["sequence"] < trigger["sequence"]
            for row in journal
        )
        report = {
            "character": client.character.name,
            "combat_event": trigger["kind"],
            "stop_seconds": round(latency, 3),
            "steps": [
                {key: value for key, value in step.items() if key not in {"before", "after"}}
                for step in steps
            ],
            "outcome": verified(),
        }
        report_path = Path(os.environ.get("WOWSWARM_BENCHMARK_REPORT", tmp_path / "proof.json"))
        write_report(report, report_path)
        print(json.dumps(report))

    world(scenario, timeout=180)
