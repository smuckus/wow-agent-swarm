"""Regression for a turn-in marker several floors above the current path."""

import asyncio
import json

import pytest

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_local_approach_from_below(world, settings, tmp_path, query, eventually, monkeypatch):
    """Reproduce the observed start of an Aldrassil approach on a disposable character."""
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")

    def prepare(name):
        [row] = eventually(
            "characters", "SELECT guid FROM characters WHERE name=%s AND online=0", name
        )
        # A recorded player position. No destination or route is supplied to the runtime.
        query(
            "characters",
            "UPDATE characters SET position_x=%s,position_y=%s,position_z=%s "
            "WHERE guid=%s AND online=0",
            10471.7,
            826.7,
            1326.6,
            row["guid"],
        )
        query(
            "characters",
            "INSERT INTO character_queststatus (guid,quest,status) VALUES (%s,3120,1)",
            row["guid"],
        )

    async def scenario(new_client):
        client = await new_client(race="night_elf", class_="druid", before_login=prepare)
        player = PlayerAPI(client)
        assert await client.wait_until(
            lambda: any(d.get("name") for d in player.snapshot(radius=None)["minimap_turn_ins"]),
            timeout=12,
        )
        first = player.snapshot(radius=None)
        [dot] = first["minimap_turn_ins"]
        print("Starting marker", dot, first["character"]["position"], flush=True)
        assert dot["approx_yards"] <= 20 and dot["approx_vertical_yards"] >= 45
        assert "guid" not in dot and "position" not in dot

        def seen():
            if any(u.get("name") == dot["name"] for u in player.snapshot(radius=None)["nearby"]):
                return "Reached visual contact"

        assert not seen()

        async def trace(step):
            print(step["action"], step["result"], client.position.rounded(), flush=True)

        async with AgentTelemetry.session(client, settings.dashboard_url) as telemetry:
            agent = QuestBaseline(
                player,
                None,
                None,
                tmp_path / "agent",
                "Reach level 10.",
                local_planner=LocalQuestPlanner(sustained=True),
                survival=True,
                predictive_mode="active",
                hierarchical_search=True,
                telemetry=telemetry,
                observe_step=trace,
                completion_check=seen,
                memory_journal=client.journal.path,
            )
            async with asyncio.timeout(180):
                await agent.run(max_decisions=24)
            assert seen() and agent.report()["planner"]["calls"] == 0
            assert client.position.z > first["character"]["position"]["z"] + 40
            records = (tmp_path / "agent" / "decisions.jsonl").read_text().splitlines()
            assert any(
                r["kind"] == "step"
                and r["action"] == "approach_known_target"
                and r["status"] == "done"
                for r in map(json.loads, records)
            )
            plans = [r for r in map(json.loads, records) if r["kind"] == "local_plan"]
            assert any(p["options"] and p["options"][0]["subject"] == dot["name"] for p in plans)

    world(scenario, timeout=240)
