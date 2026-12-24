"""Pick an observed, reachable reclaim spot away from a live hostile."""

import json
import math
import os
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_skills import coordinates
from wowswarm.evaluation.scenario_skills import CORPSE_RECLAIM_SAFE_RANGE, ScenarioSkills
from wowswarm.player import PlayerAPI
from wowswarm.runtime import ReactionScheduler, Skill

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_safe_reclaim_repositions_the_ghost_before_reviving(world, query):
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
        ground = await player.project_walkable(mob["x"], mob["y"], mob["z"])
        assert ground
        await client.move_to(*ground)
        assert await client.wait_until(lambda: client.dead, timeout=50)

        scenario = ScenarioSkills({}, player, (), None)
        scheduler = ReactionScheduler(
            player,
            {
                name: getattr(player, name)
                for name in (
                    "release_spirit",
                    "move_to",
                    "project_walkable",
                    "can_route_to",
                    "reclaim_corpse",
                )
            },
        )
        result = await scheduler.run(Skill("recover_corpse", scenario.recover_corpse))
        assert result.status == "done", (result, scheduler.trace)
        assert any(
            row["kind"] == "skill_log" and "Moved away from observed hostiles" in row["message"]
            for row in scheduler.trace
        ), scheduler.trace
        corpse = client.journal.query(("corpse_query",))[-1]
        revived = player.snapshot()["character"]
        distance = math.dist(coordinates(corpse), coordinates(revived["position"]))
        assert 10 < distance <= CORPSE_RECLAIM_SAFE_RANGE
        assert revived["alive"] and not revived["in_combat"], revived
        assert client.journal.query(("resurrected",))[-1]["source"] == "corpse"
        report = {
            "character": revived["name"],
            "corpse_distance": round(distance, 2),
            "server_confirmed_reclaim": True,
            "in_combat_after_reclaim": revived["in_combat"],
        }
        if target := os.environ.get("WOWSWARM_CORPSE_REPORT"):
            write_report(report, Path(target))
        print(json.dumps(report))

    world(scenario, timeout=170)
