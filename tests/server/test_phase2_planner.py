"""Real-planner arms sharing setup and server assertions with the preflight."""

import asyncio
import os
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from test_m2_item_repair import repair_fixture as repair_fixture
from test_m2_professions import (
    ALCHEMY_SKILL,
    EMPTY_VIAL,
    HERBALISM_SKILL,
    MINOR_HEALING_POTION,
    MINOR_HEALING_POTION_ITEM,
    PEACEBLOOM,
    SILVERLEAF,
    verify_saved_professions,
)
from test_m2_professions import profession_setup as profession_setup

from wowswarm.client.journal import Journal
from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import run_evaluation
from wowswarm.inference import InferenceSettings
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


async def run_planner_fixture(client, settings, state, goal, verify, *, profession_skills=False):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    assert tokenizer and Path(tokenizer).is_file(), "set the serving model's tokenizer.json"
    inference = InferenceSettings.from_env()

    async def already_connected(_journal_path):
        return client

    time_budget = float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"])
    death_budget = int(os.environ["WOWSWARM_PHASE2_DEATH_BUDGET"])
    async with asyncio.timeout(time_budget):
        report = await run_evaluation(
            settings if profession_skills else replace(settings, dashboard_url=None),
            inference,
            tokenizer,
            client.account,
            client.password,
            client.character.name,
            state,
            goal,
            journal_path=client.journal.path,
            client_factory=already_connected,
            profession_skills=profession_skills,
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


def profession_evidence(events, observed_professions, setup):
    offers = {}
    stock = {}
    trained = []
    purchases = []
    gathered = Counter()
    pending_herbs = {}
    loot_source = None
    crafts = []
    herbs = {SILVERLEAF, PEACEBLOOM}
    for event in events:
        match event["kind"]:
            case "trainer_offers":
                offers = {(event["trainer"], row["offer"]): row for row in event["offers"]}
            case "spell_trained":
                trained.append(offers[event["trainer"], event["offer"]])
            case "vendor_stock":
                stock = {(event["vendor"], row["entry"]): row for row in event["items"]}
            case "item_bought":
                purchases.append((stock[event["vendor"], event["entry"]], event["count"]))
            case "loot_opened":
                loot_source = event["guid"]
                pending_herbs = {}
            case "gather_opened":
                assert loot_source == int(event["node"], 16)
                assert event["skill_id"] == HERBALISM_SKILL
                pending_herbs = {
                    row["item"]: row["count"] for row in event["items"] if row["item"] in herbs
                }
            case "item_received":
                item = event["item"]
                if item in pending_herbs:
                    assert event["count"] <= pending_herbs[item]
                    pending_herbs[item] -= event["count"]
                    gathered[item] += event["count"]
            case "loot_closed":
                loot_source = None
                pending_herbs = {}
            case "crafted":
                crafts.append(event)

    assert {row["offer"] for row in trained} == {2372, 2275}
    assert sorted(row["price"] for row in trained) == sorted(setup["training_costs"])
    [(vial, vial_count)] = purchases
    assert vial["entry"] == EMPTY_VIAL and vial["price"] == setup["vial_price"]
    assert vial_count == vial["bundle_size"]
    assert all(gathered[item] > 0 for item in herbs)
    [craft] = crafts
    assert craft["recipe"] == MINOR_HEALING_POTION
    assert {row["item"]: row["count"] for row in craft["consumed"]} == {
        SILVERLEAF: 1,
        PEACEBLOOM: 1,
        EMPTY_VIAL: 1,
    }
    assert {row["item"]: row["count"] for row in craft["outputs"]} == {
        MINOR_HEALING_POTION_ITEM: 1,
    }
    professions = {row["id"]: row["value"] for row in observed_professions}
    assert professions[HERBALISM_SKILL] >= 3
    assert professions[ALCHEMY_SKILL] == craft["skill"]["after"] == 2
    inventory = {
        SILVERLEAF: gathered[SILVERLEAF] - 1,
        PEACEBLOOM: gathered[PEACEBLOOM] - 1,
        EMPTY_VIAL: vial_count - 1,
        MINOR_HEALING_POTION_ITEM: 1,
    }
    return professions, inventory


def test_planner_learns_gathers_and_crafts(
    world, settings, tmp_path, profession_setup, eventually, saveall
):
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 score command")

    async def verify(client):
        professions, inventory = profession_evidence(
            Journal.load(client.journal.path), client.professions(), profession_setup
        )
        await verify_saved_professions(
            client.guid,
            eventually,
            saveall,
            inventory,
            professions[ALCHEMY_SKILL],
            professions[HERBALISM_SKILL],
        )
        return {"professions": professions, "inventory": inventory, "money": 0}

    async def scenario(new_client):
        client = await new_client(
            class_="mage",
            before_login=lambda name: profession_setup["prepare"](name, scored=True),
        )
        player = PlayerAPI(client)

        def ready():
            snapshot = player.snapshot()
            character = snapshot["character"]
            return bool(
                character
                and character["alive"]
                and not character["in_combat"]
                and character["health"] == character["max_health"]
                and character["money"] == profession_setup["funds"]
                and not snapshot["professions"]
            )

        assert 6.8 <= client.run_speed <= 7.2, client.run_speed
        assert await client.wait_until(ready, timeout=15), "mage did not enter at full health"
        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Learn Herbalism and Alchemy, then head south and slightly east toward Goldshire. "
            "Buy an Empty Vial from Tharynn Bouden. "
            "Find live Silverleaf and Peacebloom outdoors in Elwynn Forest "
            "and craft one Minor Healing Potion.",
            verify,
            profession_skills=True,
        )

    world(scenario, timeout=float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"]) + 75)
