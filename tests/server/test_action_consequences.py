"""Paired real-planner trials. Only private numeric experience survives a reset."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from live_gear import deliver_kit
from test_m2_item_repair import repair_fixture as repair_fixture

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI
from wowswarm.runtime.transitions import examples

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.mark.parametrize("case", ["funded", "unfunded"])
def test_consequence_planner(
    world, repair_fixture, tmp_path, gm, db, eventually, monkeypatch, case
):
    report = os.environ.get("WOWSWARM_ACTION_REPORT")
    if not report:
        pytest.skip("set WOWSWARM_ACTION_REPORT and WOWSWARM_BENCHMARK_TOKENIZER")
    directory = Path(report)
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")
    tokenizer = QwenChatTokens(os.environ["WOWSWARM_BENCHMARK_TOKENIZER"])
    settings = InferenceSettings.from_env()
    setup, verify = repair_fixture
    saved = []

    def stage(name, guid):
        # The sale and repair use normal game mechanics. The disposable account
        # cleanup removes any test value remaining on failure. The Fishbone
        # Toothpick sells for exactly the 16 copper weapon repair fee.
        deliver_kit(guid=guid, name=name, gm=gm, db=db, eventually=eventually, gear=[(38, 5361)])

    async def trial(new_client, arm):
        client = await setup(
            new_client,
            funds=0 if case == "unfunded" else 16,
            after_prepare=stage if case == "unfunded" else None,
        )
        player = PlayerAPI(client)
        if case == "unfunded":
            assert await client.wait_until(
                lambda: any(
                    i.get("entry") == 5361 and i.get("sell_price")
                    for i in player.snapshot()["inventory"]
                ),
                15,
            )
            assert player.snapshot()["character"]["money"] == 0

        def completed():
            if client.journal.query(["items_repaired"]):
                return "Server confirmed repair"

        baseline = QuestBaseline(
            player,
            OpenAICompatibleBackend(settings, response_schema=lambda: baseline.response_schema),
            tokenizer,
            tmp_path / arm,
            "Restore the durability of your broken main-hand weapon.",
            survival=True,
            predictive_mode="active",
            scenario_skills=("sell",),
            completion_check=completed,
        )
        history = baseline.predictions.history
        for sample in saved:
            history.model.learn(sample)
        try:
            await baseline.run(max_decisions=8)
        except RuntimeError as err:
            if str(err) != "planner decision budget exhausted":
                raise
        records = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        calls = [json.loads(r["response"]) for r in records if r["kind"] == "planner"]
        prompts = [
            json.loads(r["messages"][-1]["content"])
            for r in records
            if r["kind"] == "planner_input"
        ]
        sale = client.journal.query(["item_sold"])
        paid = None
        if completed():
            paid = await verify(client, starting_balance=16)
        result = dict(
            arm=arm,
            case=case,
            model=settings.model,
            prior=len(saved),
            verified=bool(paid),
            sale=bool(sale),
            calls=calls,
            forecasts=[p["task_observations"].get("action_consequences") for p in prompts],
            effects=[r.get("effects", []) for r in records if r["kind"] == "step"],
            steps=[(r["action"], r["result"]) for r in records if r["kind"] == "step"],
        )
        (directory / f"{case}-{arm}.json").write_text(json.dumps(result, indent=2))
        assert calls and any(result["forecasts"])
        assert all("intention" not in call and "intention_mode" not in call for call in calls)
        if result["verified"]:
            assert any(
                e["kind"] == "repaired" and e["slot"] == "main_hand" and e["durability_gain"] > 0
                for rows in result["effects"]
                for e in rows
                if e["status"] == "verified"
            )
        if arm == "fresh":
            with closing(
                sqlite3.connect(
                    (tmp_path / arm / "transitions.sqlite").as_uri() + "?mode=ro", uri=True
                )
            ) as db_read:
                saved.extend(examples(db_read))
            assert saved
        await client.close()

    async def scenario(new_client):
        for arm in ("fresh", "experienced"):
            await trial(new_client, arm)

    world(scenario, timeout=800)
