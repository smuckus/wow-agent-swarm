"""The real planner can invoke Spirit Healer resurrection as a ghost."""

import json
import os
import time
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_real_planner_chooses_spirit_healer_for_a_dangerous_corpse(world, query, tmp_path):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER to use the real planner")

    async def scenario(new_client):
        client = await new_client(race="orc", class_="warrior")
        player = PlayerAPI(client)
        start = client.position
        mob = query(
            "mangos",
            "SELECT position_x AS x, position_y AS y, position_z AS z FROM creature "
            "WHERE id=3102 AND map=1 ORDER BY POW(position_x-%s,2)+POW(position_y-%s,2) LIMIT 1",
            start.x,
            start.y,
        )[0]

        class ObserveModel:
            async def complete(self, messages, *, max_tokens=None):
                context = json.loads(messages[-1]["content"])
                options = context.get("task_observations", {}).get("resurrection_options", {})
                if options:
                    prompts.append(options)
                return await model.complete(messages, max_tokens=max_tokens)

        prompts = []
        model = OpenAICompatibleBackend(
            InferenceSettings.from_env(),
            response_schema=lambda: baseline.response_schema,
        )
        baseline = QuestBaseline(
            player,
            ObserveModel(),
            QwenChatTokens(tokenizer),
            tmp_path / "agent",
            "Resurrect safely. A previous corpse reclaim here ended in another death. "
            "Use a visible Spirit Healer instead of risking another reclaim at this corpse.",
            completion_check=lambda: (
                "Spirit Healer resurrection confirmed"
                if any(r.get("source") == "spirit_healer" for r in player.events(("resurrected",)))
                else None
            ),
            death_budget=1,
            dreaming=False,
        )
        ground = await player.project_walkable(mob["x"], mob["y"], mob["z"])
        assert ground
        await client.move_to(*ground)
        assert await client.wait_until(lambda: client.dead, timeout=50)
        await client.release_spirit()
        assert await client.wait_until(
            lambda: client.ghost and (client.corpse_summary() or {}).get("result") == "found"
        )
        corpse = client.corpse_summary()
        assert corpse["result"] == "found"
        # Represent one earlier failed reclaim in the same place. The current death,
        # healer visibility, planner call, and resurrection are observed live.
        baseline.tracker.data["recent_deaths"] = [
            {"t": time.time() - 60, "map": corpse["map"], "x": corpse["x"], "y": corpse["y"]}
        ]
        await baseline.run(max_decisions=10)
        assert player.snapshot()["character"]["alive"]
        assert prompts and prompts[0]["spirit_heal"]["available"], prompts
        guidance = prompts[0]["spirit_heal"]
        assert guidance["additional_durability_loss_percent"] == 25
        assert "bags" in guidance["affects"]
        assert "normally none through level 10" in guidance["resurrection_sickness"].casefold()
        assert "dangerous" in guidance["when_to_use"]
        rows = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        chosen = next(
            row for row in rows if row["kind"] == "step" and row["action"] == "spirit_heal"
        )
        assert chosen["status"] == "done", chosen
        assert player.events(("resurrected",))[-1]["source"] == "spirit_healer"
        report = {"guidance": guidance, "planner_action": chosen, "server_resurrected": True}
        if target := os.environ.get("WOWSWARM_SPIRIT_HEALER_REPORT"):
            write_report(report, Path(target))
        print(json.dumps(report))

    world(scenario, timeout=150)
