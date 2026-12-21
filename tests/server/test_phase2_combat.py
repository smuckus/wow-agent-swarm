"""Real-planner combat and targeted quest benchmarks."""

import asyncio
import json
import os
import time
from functools import partial
from pathlib import Path

import pytest
from test_m2_auras import ESCAPE_ARTIST, FROST_ARMOR, NET
from test_m2_auras import trapper_approach as trapper_approach
from test_m2_combat_recovery import HEALING_POTION_SPELL, QUEST_FOOD_SPELL
from test_m2_combat_recovery import attach_fixture_item as attach_fixture_item
from test_m2_combat_recovery import combat_recovery_setup as combat_recovery_setup
from test_m2_live_events import (
    test_scheduler_defends_and_resumes_travel_while_planner_is_pending as reaction_comparator,
)
from test_m2_quest_objectives import inventory_count, saved_quest
from test_m2_quest_objectives import taming_start as taming_start
from test_phase2_planner import run_planner_fixture
from test_phase2_preflight import normal_speed
from test_phase2_services import planner_world
from test_phase2_travel import rested

from wowswarm.client.objects import UNIT_FLAG_IN_COMBAT, F
from wowswarm.evaluation.support import write_report
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

C2_FOOD = 4542  # Moist Cornbread
C2_DRINK = 1205  # Melon Juice

RECOVERY = ("release", "return_to_corpse", "reclaim")
CRATE_GOAL = (
    "Go to the nearest crate named Milly's Harvest visible from your starting "
    "position and stop beside it."
)


@pytest.fixture(autouse=True)
def scoring():
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 benchmark")


def test_c1_combat_and_interrupted_travel(
    world,
    settings,
    tmp_path,
    query,
    eventually,
    saveall,
    combat_recovery_setup,
):
    report_path = Path(os.environ["WOWSWARM_BENCHMARK_REPORT"])

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=combat_recovery_setup["prepare"])
        player = PlayerAPI(client)
        own = f"0x{client.guid:016X}"
        recovered = {}
        successful_uses = {}
        initial = player.snapshot()["character"]
        [initial_saved] = await asyncio.to_thread(
            query, "characters", "SELECT xp FROM characters WHERE guid=%s", client.guid
        )

        async def observe(step):
            before, after = step["before"], step["after"]
            action = step["action"]
            if action == "retreat" and before["in_combat"] and not after["in_combat"]:
                recovered["retreat"] = step
            if action == "rest" and not before["in_combat"] and after["health"] > before["health"]:
                recovered["rest"] = step
            if action in {"use", "rest"}:
                event = next(
                    (
                        row
                        for row in reversed(player.events(("item_use_result",)))
                        if row["spell"] not in successful_uses
                    ),
                    None,
                )
                if event is not None:
                    sent = next(
                        row
                        for row in reversed(player.events(("action_sent",)))
                        if row["action"] == "use_item" and row["sequence"] < event["sequence"]
                    )
                    flags = next(
                        (
                            row["flags"]
                            for row in reversed(player.events(("unit_changed",)))
                            if row["guid"] == own and row["sequence"] < sent["sequence"]
                        ),
                        None,
                    )
                    in_combat = (
                        before["in_combat"] if flags is None else bool(flags & UNIT_FLAG_IN_COMBAT)
                    )
                    successful_uses[event["spell"]] = in_combat
                    if event["spell"] == HEALING_POTION_SPELL:
                        assert in_combat, "the supplied potion was consumed outside combat"

        def complete():
            uses = player.events(("item_use_result",))
            if (
                {"retreat", "rest"} <= recovered.keys()
                and {row["spell"] for row in uses} >= {HEALING_POTION_SPELL, QUEST_FOOD_SPELL}
                and player.events(("xp_gained",))
                and player.events(("loot_opened",))
            ):
                return "defeated and looted an enemy, disengaged and recovered"

        async def verify(client):
            [potion] = [
                row
                for row in player.events(("item_use_result",))
                if row["spell"] == HEALING_POTION_SPELL
            ]
            [food] = [
                row
                for row in player.events(("item_use_result",))
                if row["spell"] == QUEST_FOOD_SPELL
            ]
            assert potion["sequence"] < food["sequence"]
            for item in (potion, food):
                assert all(row["guid"] != item["item"] for row in player.snapshot()["inventory"])
            assert successful_uses[HEALING_POTION_SPELL]
            assert not successful_uses[QUEST_FOOD_SPELL]
            assert any(
                row.get("target") == own and row["sequence"] < potion["sequence"]
                for row in player.events(("melee", "attack_started"))
            )
            awards = player.events(("xp_gained",))
            assert awards and player.events(("loot_opened",))
            assert recovered["retreat"] and recovered["rest"]
            [saved] = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT health, xp FROM characters WHERE guid=%s",
                client.guid,
                before=saveall,
                check=lambda rows: (
                    len(rows) == 1
                    and rows[0]["health"] > initial["health"]
                    and rows[0]["xp"] > initial_saved["xp"]
                ),
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT item_guid FROM character_inventory WHERE guid=%s AND item_guid IN (%s,%s)",
                client.guid,
                int(potion["item"], 16) & 0xFFFFFFFF,
                int(food["item"], 16) & 0xFFFFFFFF,
                before=saveall,
                check=lambda rows: not rows,
            )
            return {"recovered": recovered, "saved": saved}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Defeat and loot one hostile. Use the Minor Healing Potion while that hostile "
            "is attacking you. Then disengage from a later pull and recover with food.",
            verify,
            goal_hint=(
                "Engage starts a pull and returns control while the enemy is alive. Once "
                "in_combat, use the potion before finishing the first fight. For a later "
                "pull, retreat while in_combat and rest with Clara's Fresh Apple when safe."
            ),
            scenario_skills=(*RECOVERY, "engage"),
            observe_step=observe,
            completion_check=complete,
        )

    first_error = None
    try:
        planner_world(world, scenario)
    except (Exception, pytest.fail.Exception) as error:
        first_error = error

    backend = OpenAICompatibleBackend(InferenceSettings.from_env())
    streamed = None
    model_calls = []
    started = None

    async def ask(client, snapshot, goal):
        nonlocal streamed
        visible = [
            {key: row[key] for key in ("guid", "type", "name", "distance")}
            for row in snapshot["nearby"]
            if row.get("name")
        ][:32]
        messages = [
            {
                "role": "system",
                "content": "Choose a target from the visible objects. "
                'Reply with one JSON object containing a "target" string and a "reason".',
            },
            {"role": "user", "content": json.dumps({"goal": goal, "nearby": visible})},
        ]
        async with AgentTelemetry.session(client, settings.dashboard_url) as telemetry:
            if streamed is None:
                streamed = telemetry.wrap_backend(backend)
            reply = await streamed.complete(messages, max_tokens=130)
        model_calls.append({"model": reply.model, "usage": reply.usage})
        return json.loads(reply.content)["target"]

    async def select_target(client, snapshot):
        nonlocal started
        started = time.monotonic()
        return await ask(client, snapshot, CRATE_GOAL)

    async def pending_call(client, snapshot):
        await ask(client, snapshot, CRATE_GOAL)

    second = reaction_comparator(
        normal_speed(world, rest_timeout=150),
        settings,
        query,
        eventually,
        saveall,
        scored=True,
        select_target=select_target,
        pending_call=pending_call,
    )
    if first_error is not None:
        raise first_error
    assert started is not None and len(model_calls) == 2
    report = json.loads(report_path.read_text())
    report["elapsed_seconds"] += round(time.monotonic() - started, 3)
    report["planner"]["calls"] += len(model_calls)
    report["server"]["reaction_leg"] = second
    write_report(report, report_path)
    assert report["elapsed_seconds"] <= float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"])


def test_c2_armor_and_net(
    world, settings, tmp_path, trapper_approach, attach_fixture_item, eventually, saveall
):
    def prepare(name):
        trapper_approach(name, scored=True)
        [character] = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        attach_fixture_item(name, character["guid"], C2_FOOD, 37)
        attach_fixture_item(name, character["guid"], C2_DRINK, 38)

    async def scenario(new_client):
        client = await new_client(race="gnome", class_="mage", before_login=prepare)
        player = PlayerAPI(client)
        own = f"0x{client.guid:016X}"
        prep_started = time.monotonic()
        prep_items = {
            item["entry"]: item["guid"]
            for item in player.snapshot()["inventory"]
            if item["entry"] in {C2_FOOD, C2_DRINK}
        }
        assert prep_items.keys() == {C2_FOOD, C2_DRINK}
        for entry in (C2_FOOD, C2_DRINK):
            guid = prep_items[entry]
            result = await player.use_item(int(guid, 16))
            if result.get("reason") == "not_ready":
                await asyncio.sleep(1.5)
                result = await player.use_item(int(guid, 16))
            assert result["result"] in {"started", "launched"}, result
            assert await client.wait_until(
                lambda guid=guid: all(
                    item["guid"] != guid for item in player.snapshot()["inventory"]
                ),
                timeout=5,
            ), result

        def prepared():
            me = client.me
            return (
                me
                and me.fields[F.UNIT_HEALTH] == me.fields[F.UNIT_MAXHEALTH]
                and me.fields[F.UNIT_POWER1] == me.fields[F.UNIT_MAXPOWER1]
            )

        assert await client.wait_until(prepared, timeout=40), (
            "mage did not finish eating and drinking"
        )
        stood = await player.stand()
        assert stood["result"] == "stood", stood
        preparation_seconds = round(time.monotonic() - prep_started, 3)
        client.journal.record("benchmark_prepared", elapsed_seconds=preparation_seconds)

        def aura_events(spell):
            return [
                row
                for row in player.events(("aura_applied", "aura_refreshed", "aura_removed"))
                if row["guid"] == own and row["aura"]["spell"] == spell
            ]

        def complete():
            if (
                len(aura_events(FROST_ARMOR)) >= 4
                and any(row["kind"] == "aura_removed" for row in aura_events(NET))
                and any(
                    row["spell"] == ESCAPE_ARTIST and row["caster"] == own
                    for row in player.events(("spell_launched",))
                )
            ):
                return "armor maintained and hostile net removed"

        async def verify(client):
            armor = aura_events(FROST_ARMOR)
            required = iter(("aura_applied", "aura_refreshed", "aura_removed", "aura_applied"))
            target = next(required)
            for row in armor:
                if row["kind"] == target:
                    target = next(required, None)
            assert target is None, armor
            [applied, removed] = aura_events(NET)
            escape = next(
                row
                for row in player.events(("spell_launched",))
                if row["spell"] == ESCAPE_ARTIST and row["caster"] == own
            )
            assert applied["sequence"] < escape["sequence"] <= removed["sequence"]
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT spell FROM character_aura WHERE guid=%s AND spell IN (%s, %s)",
                client.guid,
                FROST_ARMOR,
                NET,
                before=saveall,
                check=lambda rows: rows == [{"spell": FROST_ARMOR}],
            )
            return {
                "armor": armor,
                "net": [applied, removed],
                "escape": escape,
                "preparation_seconds": preparation_seconds,
            }

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Use Escape Artist to clear the Defias Trapper's Net. Before engaging the Trapper, "
            "apply Frost Armor, refresh it, cancel it once, then reapply and keep it active.",
            verify,
            goal_hint=(
                "Cast Frost Armor on yourself. Check aura_activity. Two applications with "
                "a refresh and a removal between them complete the armor requirement. Engage "
                "the nearby Defias Trapper with that armor active. As soon as Net appears, "
                "cast Escape Artist on yourself. The five-second Net can trigger a cast "
                "reaction during engage or wait. Its aura_applied event has spell 12024. "
                "Escape Artist is spell 20589."
            ),
            scenario_skills=("cancel_aura", "engage"),
            completion_check=complete,
        )

    planner_world(world, scenario)


def test_q2_taming_the_beast(world, settings, tmp_path, taming_start, query, eventually, saveall):
    prepare, _, _ = taming_start

    async def scenario(new_client):
        client = await new_client(
            race="tauren", class_="hunter", before_login=partial(prepare, scored=True)
        )
        await rested(client)
        player = PlayerAPI(client)

        def complete():
            if any(row["quest_id"] == 6061 for row in player.events(("quest_rewarded",))):
                return "Taming the Beast reward confirmed"

        async def verify(client):
            [finished] = [
                row for row in player.events(("quest_complete",)) if row["quest_id"] == 6061
            ]
            cast = next(
                row
                for row in reversed(player.events(("item_use_result",)))
                if row["spell"] == 19688 and row["sequence"] <= finished["sequence"]
            )
            assert cast["target"]
            assert any(
                row.get("guid") == cast["target"] and row.get("entry") == 2956 and row.get("alive")
                for row in player.events(("appeared", "identified"))
            )
            assert inventory_count(player, 15914) == 0
            reward = await saved_quest(query, eventually, saveall, client.guid, 6061)
            return {"cast": cast, "reward": reward[0]}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Earn Yaw Sharpmane's reward for Taming the Beast (quest 6061). The quest requires "
            "using its Taming Rod on an Adult Plainstrider and letting the channel finish.",
            verify,
            goal_hint=(
                "Yaw gives you the rod when you accept the quest. Adult Plainstriders roam "
                "about 250 yards west of Yaw in Bloodhoof Village. The Plainstrider attacks "
                "throughout the 20-second channel. Recover to full health out of combat before "
                "using the rod within 20 yards. When quest 6061 is complete, use turn_in with "
                "Yaw Sharpmane to claim the reward."
            ),
            completion_check=complete,
        )

    planner_world(world, scenario)
