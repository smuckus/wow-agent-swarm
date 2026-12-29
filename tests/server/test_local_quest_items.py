"""Local objective decisions on the same disposable characters as the client tests."""

import asyncio
import os
import time

import pytest
import test_m2_quest_objectives as scenarios
from test_m2_quest_objectives import taming_start as taming_start

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.fixture
def no_model(monkeypatch):
    async def no_inference(*args, **kwargs):
        pytest.fail("unexpected inference")

    monkeypatch.setattr(QuestBaseline, "_decide", no_inference)


@pytest.fixture
def local(tmp_path, no_model):
    async def run(player):
        snapshot = player.snapshot(radius=None)
        cursor = snapshot["event_sequence"]

        async def trace(step):
            print(step["action"], step["args"], step["status"], step["result"], flush=True)

        def progress():
            if player.events(("quest_complete", "quest_item"), after=cursor):
                return "quest progress observed"
            return None

        agent = QuestBaseline(
            player,
            None,
            None,
            tmp_path / "agent",
            "Advance your active quests.",
            local_planner=LocalQuestPlanner(),
            completion_check=progress,
            observe_step=trace,
        )
        await agent.run(max_decisions=6)
        report = agent.report()
        print(report["planner"], flush=True)
        assert report["planner"]["calls"] == 0 and report["planner"]["local_decisions"] > 0
        assert report["completed"] and report["invalid_actions"] == 0
        [used] = player.events(("item_use_result",), after=cursor)
        print(used, flush=True)
        return used

    return run


def test_local_proximity(world, settings, query, eventually, db, saveall, local):
    scenarios.test_use_quest_item_near_live_enemy(
        world, settings, query, eventually, db, saveall, local=local
    )


def test_local_channel(world, query, eventually, saveall, taming_start, local):
    scenarios.test_use_targeted_quest_item_on_live_creature(
        world, query, eventually, saveall, taming_start, local=local
    )


def test_local_corpse(world, settings, query, eventually, db, gm, saveall, local):
    scenarios.test_use_quest_item_on_corpse(
        world, settings, query, eventually, db, gm, saveall, local=local
    )


@pytest.mark.skipif(
    not os.getenv("WOWSWARM_LOCAL_HELD_OUT"), reason="opt-in autonomous quest trial"
)
def test_local_held_out(world, tmp_path, db, query, eventually, saveall, no_model):
    # The evaluator picks a starting point at the giver. No objective spawns,
    # route, target, item, quest name or ID go to the planner.
    quest = 5441
    [start] = query(
        "mangos",
        "SELECT c.map, c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_questrelation r ON r.id=c.id WHERE r.quest=%s LIMIT 1",
        quest,
    )

    def prepare(name):
        scenarios.seed_character(
            name,
            eventually=eventually,
            db=db,
            level=4,
            map_id=start["map"],
            start=(start["x"] + 1, start["y"], start["z"]),
            ordinary_resources=True,
        )

    async def scenario(new_client):
        client = await new_client(race="orc", class_="warrior", before_login=prepare)
        player = PlayerAPI(client)
        await client.wait_until(
            lambda: any(u.get("quest_status") == "available" for u in player.snapshot()["nearby"]),
            timeout=6,
        )
        then = time.monotonic()

        async def trace(step):
            counts = client.quest_log.get(quest, {}).get("counts")
            print(
                round(time.monotonic() - then, 1),
                step["action"],
                step["args"],
                step["status"],
                step["result"],
                counts,
                flush=True,
            )

        def reward():
            if any(r["quest_id"] == quest for r in player.events(("quest_rewarded",))):
                return "reward observed"
            return None

        agent = QuestBaseline(
            player,
            None,
            None,
            tmp_path / "agent",
            "Earn a quest reward.",
            local_planner=LocalQuestPlanner(),
            completion_check=reward,
            observe_step=trace,
            survival=True,
            predictive_mode="active",
            hierarchical_search=True,
        )
        try:
            async with asyncio.timeout(240):
                await agent.run(max_decisions=75)
        finally:
            report = agent.report()
            print("planner", report["planner"], flush=True)
            credited = [e for e in player.events(("quest_kill",)) if e["quest_id"] == quest]
            progress = max((event["kill_count"] for event in credited), default=0)
            rewarded = bool(reward())
            print("server counter", progress, "reward observed", rewarded, flush=True)
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT q.quest,q.status,q.rewarded,q.mob_count1,c.xp FROM character_queststatus q "
                "JOIN characters c ON c.guid=q.guid WHERE q.guid=%s AND q.quest=%s",
                client.guid,
                quest,
                before=saveall,
                check=lambda rows: (
                    len(rows) == 1
                    and bool(rows[0]["rewarded"]) == rewarded
                    and (rewarded or rows[0]["mob_count1"] >= progress)
                ),
            )
            print("server", rows, flush=True)
        assert report["planner"]["calls"] == 0 and report["invalid_actions"] == 0
        assert rows[0]["rewarded"] and rows[0]["xp"] > 0
        assert progress == 5

    world(scenario, timeout=300)
