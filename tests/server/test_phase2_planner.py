"""Real-planner arms sharing setup and server assertions with the preflight."""

import asyncio
import os
from dataclasses import replace
from pathlib import Path

import pytest
from test_m2_item_repair import repair_fixture as repair_fixture

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import run_evaluation
from wowswarm.inference import InferenceSettings

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


async def run_planner_fixture(client, settings, state, goal, verify):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    assert tokenizer and Path(tokenizer).is_file(), "set the serving model's tokenizer.json"
    inference = InferenceSettings.from_env()

    async def already_connected(_journal_path):
        return client

    time_budget = float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"])
    death_budget = int(os.environ["WOWSWARM_PHASE2_DEATH_BUDGET"])
    async with asyncio.timeout(time_budget):
        report = await run_evaluation(
            replace(settings, dashboard_url=None),
            inference,
            tokenizer,
            client.account,
            client.password,
            client.character.name,
            state,
            goal,
            journal_path=client.journal.path,
            client_factory=already_connected,
        )
    report["server"] = await verify(client)
    assert report["completed"] is True
    assert report["planner"]["calls"] > 0
    assert report["elapsed_seconds"] <= time_budget
    assert report["deaths"] <= death_budget
    write_report(report, os.environ["WOWSWARM_BENCHMARK_REPORT"])


def test_planner_repairs_weapon(world, settings, tmp_path, repair_fixture):
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 score command")

    setup, verify = repair_fixture

    async def scenario(new_client):
        client = await setup(new_client)
        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Repair your broken weapon at a repair vendor.",
            verify,
        )

    world(scenario, timeout=360)
