"""Real-planner arms sharing setup and server assertions with the preflight."""

import asyncio
import json
import os
from collections import Counter
from pathlib import Path

import pytest
from live_gear import MAGE_ARCANE_EXPLOSION
from test_m2_item_repair import repair_fixture as repair_fixture
from test_m2_professions import (
    ALCHEMY_SKILL,
    EMPTY_VIAL,
    FIND_HERBS,
    HERB_GATHERING,
    HERBALISM_SKILL,
    MINOR_HEALING_POTION,
    MINOR_HEALING_POTION_ITEM,
    PEACEBLOOM,
    SILVERLEAF,
    verify_saved_professions,
    wait_skill,
)
from test_m2_professions import profession_setup as profession_setup

from wowswarm.client.journal import Journal
from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import run_evaluation
from wowswarm.inference import InferenceSettings
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


async def run_planner_fixture(
    client,
    settings,
    state,
    goal,
    verify,
    *,
    goal_hint=None,
    scenario_skills=(),
    scenario_counterpart=None,
    observe_step=None,
    max_decisions=64,
    profession_skills=False,
    completion_check=None,
):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    assert tokenizer and Path(tokenizer).is_file(), "set the serving model's tokenizer.json"
    inference = InferenceSettings.from_env()

    async def already_connected(_journal_path):
        return client

    time_budget = float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"])
    death_budget = int(os.environ["WOWSWARM_PHASE2_DEATH_BUDGET"])
    async with asyncio.timeout(time_budget):
        report = await run_evaluation(
            settings,
            inference,
            tokenizer,
            client.account,
            client.password,
            client.character.name,
            state,
            goal,
            goal_hint=goal_hint,
            scenario_skills=scenario_skills,
            scenario_counterpart=scenario_counterpart,
            observe_step=observe_step,
            death_budget=death_budget,
            journal_path=client.journal.path,
            client_factory=already_connected,
            max_decisions=max_decisions,
            profession_skills=profession_skills,
            completion_check=completion_check,
        )
    report["server"] = await verify(client)
    assert report["completed"] is True
    assert report["planner"]["calls"] > 0
    assert report["elapsed_seconds"] <= time_budget
    assert report["deaths"] <= death_budget
    write_report(report, os.environ["WOWSWARM_BENCHMARK_REPORT"])


def test_fresh_level_one_earns_first_quest_reward(
    world, settings, tmp_path, query, eventually, saveall, monkeypatch
):
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run with the real planner benchmark settings")
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")
    state = tmp_path / "agent"
    goal = "Earn your first quest reward."

    async def scenario(new_client):
        client = await new_client(race="human", class_="warrior")
        spawn = client.position.rounded()
        [initial] = await asyncio.to_thread(
            query, "characters", "SELECT level, xp FROM characters WHERE guid=%s", client.guid
        )
        assert initial == {"level": 1, "xp": 0}
        assert not client.quest_log

        def complete():
            if client.journal.query(("quest_rewarded",)):
                return "The server reported the first quest reward"

        async def verify(client):
            [reward] = client.journal.query(("quest_rewarded",))
            quest = reward["quest_id"]
            acceptance = next(
                row for row in client.journal.query(("quest_accepted",)) if row["quest_id"] == quest
            )
            assert acceptance["sequence"] < reward["sequence"]
            assert any(
                row["guid"] == acceptance["guid"]
                and row["status"] == "available"
                and row["sequence"] < acceptance["sequence"]
                for row in client.journal.query(("questgiver_status",))
            )
            prompts = [
                json.loads(row["messages"][-1]["content"])
                for row in Journal.load(state / "decisions.jsonl")
                if row["kind"] == "planner_input"
            ]
            assert prompts and all(prompt["goal"] == goal for prompt in prompts)
            assert any(
                marker["quest_status"] == "available"
                for prompt in prompts
                for marker in prompt.get("task_observations", {}).get("visible_quest_markers", ())
            )
            [saved] = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT q.quest, q.rewarded, c.level, c.xp FROM character_queststatus q "
                "JOIN characters c ON c.guid=q.guid WHERE c.guid=%s AND q.quest=%s",
                client.guid,
                quest,
                check=lambda rows: len(rows) == 1 and rows[0]["rewarded"] and rows[0]["xp"] > 0,
                before=saveall,
            )
            return {"spawn": spawn, "initial": initial, **saved}

        await run_planner_fixture(
            client, settings, state, goal, verify, max_decisions=96, completion_check=complete
        )

    world(scenario, timeout=float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"]) + 60)


def test_planner_repairs_weapon(world, settings, tmp_path, repair_fixture):
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 score command")

    setup, verify = repair_fixture

    async def scenario(new_client):
        client = await setup(new_client)
        repairer = next(
            (row["name"] for row in client.nearby(40) if row.get("can_repair") and row.get("name")),
            None,
        )

        def complete():
            if client.journal.query(("items_repaired",)):
                return "The server confirmed the equipment repair"

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Repair your broken main-hand weapon through a repair vendor.",
            verify,
            goal_hint=(
                f"{repairer} is a nearby repair vendor. Use the vendor's name as the repair target."
                if repairer
                else "Choose a name from visible_repairers as the repair target."
            ),
            completion_check=complete,
        )

    world(scenario, timeout=360)


def profession_evidence(events, observed_professions, carried_vials):
    gathered = Counter()
    pending_herbs = {}
    loot_source = None
    crafts = []
    herbs = {SILVERLEAF, PEACEBLOOM}
    for event in events:
        match event["kind"]:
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
    assert professions[HERBALISM_SKILL] > 0
    assert professions[ALCHEMY_SKILL] == craft["skill"]["after"]
    inventory = {
        SILVERLEAF: gathered[SILVERLEAF] - 1,
        PEACEBLOOM: gathered[PEACEBLOOM] - 1,
        EMPTY_VIAL: carried_vials,
        MINOR_HEALING_POTION_ITEM: 1,
    }
    return professions, inventory


def gather_reaction_evidence(decisions, events):
    """Prove a planner-armed watch interrupted movement and looted its live sighting."""
    observed = {row["sequence"]: row for row in events}
    arm = None
    for row in decisions:
        if row["kind"] == "reaction_armed":
            arm = row
        elif row["kind"] in {"model_call", "planner", "step"}:
            arm = None
        if row["kind"] != "reaction_step" or not arm:
            continue
        if arm["skill"] != "gather" or arm["action"] not in {
            "move_by_bearing",
            "search_nearby",
            "follow_road_segment",
        }:
            continue
        trace = row["records"]
        selected = next((event for event in trace if event["kind"] == "reaction_selected"), None)
        if selected is None:
            continue
        sighting = observed[selected["cause_sequence"]]
        assert sighting["kind"] in {"appeared", "identified"}
        assert sighting["kind"] in arm["events"]
        interrupted = next(
            event
            for event in trace
            if event["kind"] == "skill_interrupted" and event.get("by") == selected["invocation"]
        )
        assert interrupted["skill"] == arm["action"]
        assert interrupted["trigger_sequence"] == sighting["sequence"]
        gathering = [event for event in trace if event.get("invocation") == selected["invocation"]]
        completed = next((event for event in gathering if event["kind"] == "skill_completed"), None)
        if completed is None:
            continue
        assert any(
            event["kind"] == "action_returned"
            and event["action"] == "loot_item"
            and event["result"]["result"] == "stored"
            for event in gathering
        )
        gathered = next(
            event
            for event in events
            if sighting["sequence"] < event["sequence"] <= completed["event_sequence"]
            and event["kind"] == "gather_opened"
            and event["node"] == sighting["guid"]
        )
        assert arm["inputs"]["target"].casefold() in (
            gathered["name"].casefold(),
            gathered["node"].casefold(),
        )
        assert selected["sequence"] < interrupted["sequence"] < completed["sequence"]
        return {
            "herb": gathered["name"],
            "node": gathered["node"],
            "action": interrupted["skill"],
            "sighting_sequence": sighting["sequence"],
            "gather_sequence": gathered["sequence"],
        }
    raise AssertionError("no planner-armed reaction interrupted scouting and gathered a live herb")


def test_planner_learns_gathers_and_crafts(
    world, settings, tmp_path, profession_setup, eventually, saveall
):
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 score command")

    async def verify(client):
        events = Journal.load(client.journal.path)
        reactions = gather_reaction_evidence(
            Journal.load(tmp_path / "agent" / "decisions.jsonl"), events
        )
        carried_vials = sum(
            item["count"] for item in client.carried_inventory if item["entry"] == EMPTY_VIAL
        )
        professions, inventory = profession_evidence(events, client.professions(), carried_vials)
        money = client.money
        await verify_saved_professions(
            client.guid,
            eventually,
            saveall,
            inventory,
            professions[ALCHEMY_SKILL],
            professions[HERBALISM_SKILL],
            money=money,
        )
        return {
            "professions": professions,
            "inventory": inventory,
            "money": money,
            "gather_reaction": reactions,
        }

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
        assert MAGE_ARCANE_EXPLOSION in client.spells

        def complete():
            crafted = any(
                event["recipe"] == MINOR_HEALING_POTION for event in player.events(("crafted",))
            )
            if crafted and any(
                item["entry"] == MINOR_HEALING_POTION_ITEM for item in client.carried_inventory
            ):
                return "A crafted Minor Healing Potion is in the carried inventory"

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Craft one Minor Healing Potion.",
            verify,
            goal_hint=(
                "Alchemy makes the potion from Silverleaf, Peacebloom, and one Empty Vial. "
                "Picking Silverleaf or Peacebloom requires learned Herbalism. Herbalist Pomeroy "
                "offers Apprentice Herbalist if Herbalism is missing. Live herbs grow outdoors "
                "in Elwynn Forest. Goldshire is south and slightly east along the road. "
                "Tharynn Bouden is one possible vial vendor there. "
                "Arcane Explosion hits nearby enemies and can be cast without a target."
            ),
            max_decisions=192,
            profession_skills=True,
            completion_check=complete,
        )

    world(scenario, timeout=float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"]) + 75)


def test_planner_gathers_spotted_herb(world, settings, tmp_path, query, eventually):
    """Verify the natural-node reaction separately from the full S8 outcome."""
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run as a focused Phase 2 planner check")
    navigator = Navigator(settings.navigation_url)
    # The observer checks live meadows along the Goldshire route before goal release.
    meadows = ((-9670.0, 147.0, 53.0), (-9410.0, -33.0, 64.0), (-9802.0, -386.0, 30.0))

    def prepare(name, start):
        guid = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)[0][
            "guid"
        ]
        query(
            "characters",
            "UPDATE characters SET level = 60, health = 65535, power1 = 65535, map = 0, "
            "position_x = %s, position_y = %s, position_z = %s WHERE guid = %s",
            *start,
            guid,
        )
        query(
            "characters",
            "INSERT INTO character_skills (guid, skill, value, max) VALUES (%s, %s, 1, 75)",
            guid,
            HERBALISM_SKILL,
        )
        for spell in (HERB_GATHERING, FIND_HERBS):
            query(
                "characters",
                "INSERT INTO character_spell (guid, spell, active, disabled) VALUES (%s, %s, 1, 0)",
                guid,
                spell,
            )

    async def login(new_client, start):
        client = await new_client(class_="mage", before_login=lambda name: prepare(name, start))
        await wait_skill(PlayerAPI(client), HERBALISM_SKILL, 1)
        assert (await PlayerAPI(client).track(HERBALISM_SKILL))["result"] == "tracking"
        return client

    async def verify(client):
        events = Journal.load(client.journal.path)
        evidence = gather_reaction_evidence(
            Journal.load(tmp_path / "agent" / "decisions.jsonl"), events
        )
        assert any(row["kind"] == "item_received" and row["item"] == PEACEBLOOM for row in events)
        return {"focused": True, "gather_reaction": evidence}

    async def scenario(new_client):
        nodes = []
        for meadow in meadows:
            meadow_ground = await navigator.anearest(0, meadow, search=(5.0, 5.0, 20.0))
            if meadow_ground is None:
                continue
            observer = await login(new_client, meadow_ground)
            observer_player = PlayerAPI(observer)

            def visible_peacebloom(observer_player=observer_player):
                return [
                    row
                    for row in observer_player.tracked_nodes(90)
                    if row.get("guid") and row.get("name") == "Peacebloom"
                ]

            if await observer.wait_until(visible_peacebloom, timeout=5):
                nodes = visible_peacebloom()
            await observer.close()
            if nodes:
                break
        assert nodes, "no live Peacebloom was visible from the test meadows"
        node = nodes[0]
        position = node["position"]
        start = await navigator.anearest(
            0, (position["x"] + 115, position["y"], position["z"]), search=(5.0, 5.0, 25.0)
        )
        assert start
        client = await login(new_client, start)
        player = PlayerAPI(client)
        assert all(row.get("guid") != node["guid"] for row in player.tracked_nodes(130))
        decisions = tmp_path / "agent" / "decisions.jsonl"

        def reached():
            if not any(row["entry"] == PEACEBLOOM for row in player.snapshot()["inventory"]):
                return None
            audit = Journal.load(decisions) if decisions.exists() else []
            if not any(row["kind"] == "reaction_outcome" and row["succeeded"] for row in audit):
                return None
            gather_reaction_evidence(audit, client.journal.query())
            return "confirmed Peacebloom gathered by the armed reaction"

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Scout south for a live Peacebloom. Arm a reaction on your scout to gather it when "
            "it appears. Finish once you have gathered it.",
            verify,
            profession_skills=True,
            completion_check=reached,
        )

    world(scenario, timeout=150)
