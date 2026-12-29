"""Normal-spawn local quest trial. Only the evaluator reads server tables."""

import asyncio

import pytest

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.mark.parametrize("race", ["human", "undead", "orc"])
def test_local_first_reward(race, world, tmp_path, query, eventually, saveall, monkeypatch):
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")

    async def no_inference(*args, **kwargs):
        pytest.fail("local planner attempted inference")

    monkeypatch.setattr(QuestBaseline, "_decide", no_inference)

    async def scenario(new_client):
        client = await new_client(race=race, class_="warrior")
        [before] = await asyncio.to_thread(
            query, "characters", "SELECT level,xp FROM characters WHERE guid=%s", client.guid
        )
        assert before == {"level": 1, "xp": 0}
        assert not client.quest_log
        print(client.character.name, client.position.rounded(), before, tmp_path, flush=True)

        async def trace(step):
            print(step["action"], step["args"], step["status"], step["result"], flush=True)

        agent = QuestBaseline(
            PlayerAPI(client),
            None,
            None,
            tmp_path / "agent",
            "Earn your first quest reward.",
            local_planner=LocalQuestPlanner(),
            telemetry=getattr(client, "_agent_telemetry_session", None),
            required_rewards=1,
            survival=True,
            predictive_mode="active",
            hierarchical_search=True,
            observe_step=trace,
        )
        await agent.run(max_decisions=40)
        report = agent.report()
        print(report, flush=True)
        assert report["completed"] and report["planner"]["calls"] == 0
        assert report["planner"]["local_decisions"] > 0
        assert report["invalid_actions"] == 0
        reward = client.journal.query(("quest_rewarded",))[0]
        acceptance = next(
            e
            for e in client.journal.query(("quest_accepted",))
            if e["quest_id"] == reward["quest_id"]
        )
        assert any(
            int(str(e["guid"]), 0) == acceptance["guid"]
            and e.get("quest_status", e.get("status")) == "available"
            and e["sequence"] < acceptance["sequence"] < reward["sequence"]
            for e in client.journal.query(("questgiver_status", "appeared", "identified"))
        )
        [saved] = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT q.quest, q.rewarded, c.level, c.xp FROM character_queststatus q "
            "JOIN characters c ON c.guid=q.guid WHERE c.guid=%s AND q.quest=%s",
            client.guid,
            reward["quest_id"],
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["rewarded"]
                and (rows[0]["xp"] > 0 or rows[0]["level"] > 1)
            ),
            before=saveall,
        )
        print("Verified on server", saved, flush=True)

    world(scenario, timeout=180)
