"""Real planner equipment and combat consumable checks on a disposable character."""

import asyncio
import json
import os

import pytest
from live_gear import prepare_kit
from test_phase3_quest_transfer import reconnect_disposable_character
from test_progress_evidence import progress_planner

from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime.context import StateInspection

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

CLOAK, MAIL_LEGS, POTION = 5405, 4917, 118
FIREBALL = 133


def test_planner_equips_usable_gear_and_uses_healing_potion(
    world,
    settings,
    gm,
    db,
    eventually,
    saveall,
    tmp_path,
    monkeypatch,
):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER for real-planner tests")
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")

    def prepare(name):
        [row] = eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
        prepare_kit(
            guid=row["guid"],
            name=name,
            gm=gm,
            db=db,
            eventually=eventually,
            gear=((23, CLOAK), (24, MAIL_LEGS), (25, POTION)),
            spells=(FIREBALL,),
            skills=(415,),
            skill_rank=1,
        )

    async def inspect(player, baseline, section, match):
        answer = await baseline.planner_context.answer_inspection(
            player.snapshot(),
            StateInspection(section, match),
        )
        assert answer.matches == 1, answer
        return answer.rows[0]

    async def scenario(new_client):
        client = await new_client(class_="mage", before_login=prepare)
        player = PlayerAPI(client)
        assert await client.wait_until(
            lambda: len(player.snapshot()["equipment_options"]) == 2,
            timeout=10,
        )

        def protection_ready():
            if any(item and item["entry"] == CLOAK for item in player.snapshot()["equipment"]):
                return "The character has equipped the carried cloak."

        preparation = progress_planner(
            player,
            tmp_path / "equipment",
            "Prepare for the next fight. Improve your protection with suitable gear you carry.",
            protection_ready,
            tokenizer,
        )
        cloak = await inspect(player, preparation, "equipment_options", "Draped Cloak")
        mail = await inspect(player, preparation, "equipment_options", "Battleworn Chain Leggings")
        assert cloak["eligibility"] == "eligible" and cloak["stat_changes"]["armor"] == 5
        assert mail["eligibility"] == "blocked" and "Mail proficiency" in mail["blockers"][0]
        manual = await inspect(player, preparation, "game_manual", "equipment_stats")
        assert "Stamina raises maximum health" in manual["body"][0]

        await preparation.run(max_decisions=6)
        assert protection_ready()
        rows = [json.loads(line) for line in preparation.audit_path.read_text().splitlines()]
        actions = [json.loads(row["response"]) for row in rows if row["kind"] == "planner"]
        assert not any(
            decision.get("action") == "equip"
            and str(decision.get("item")).casefold()
            in {
                "battleworn chain leggings",
                str(MAIL_LEGS),
            }
            for decision in actions
        )

        navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
        position = await navigator.anearest(0, (-9079.0, -201.0, 72.0), search=(8, 10, 8))
        assert position is not None

        def stage_fight(name):
            with db.lock, db("characters").cursor() as cursor:
                cursor.execute(
                    "UPDATE characters SET level=8, health=60, power1=65535, map=0, "
                    "position_x=%s, position_y=%s, position_z=%s WHERE name=%s AND online=0",
                    (*position, name),
                )
                assert cursor.rowcount == 1

        client = await reconnect_disposable_character(new_client, client, eventually, stage_fight)
        player = PlayerAPI(client)
        assert await client.wait_until(
            lambda: bool(player.snapshot()["consumables"]),
            timeout=10,
        )
        assert any(item and item["entry"] == CLOAK for item in player.snapshot()["equipment"])
        character = player.snapshot()["character"]
        assert 0 < character["health"] < character["max_health"] / 2, character
        self_guid = character["guid"]

        def nearby_target():
            return min(
                (
                    unit
                    for unit in player.snapshot(radius=70)["nearby"]
                    if unit.get("entry") == 38
                    and unit["alive"]
                    and unit["distance"] > 9
                    and not unit["in_combat"]
                    and unit["health"] == unit["max_health"]
                ),
                key=lambda unit: unit["distance"],
                default=None,
            )

        def in_danger():
            current = player.snapshot()["character"]
            return current["in_combat"] and (
                0 < current["health"] < current["max_health"] / 2
                and any(event["target"] == self_guid for event in player.events(("melee",)))
            )

        for _ in range(3):
            assert await client.wait_until(nearby_target, timeout=10)
            target = nearby_target()
            if target["distance"] > 29:
                point = target["position"]
                await player.move_to(
                    point["x"],
                    point["y"],
                    point["z"],
                    max_yards=target["distance"] - 24,
                )
            guid = int(target["guid"], 16)
            await player.face(guid)
            assert (await player.cast(FIREBALL, guid))["result"] in {"started", "launched"}
            if await client.wait_until(in_danger, timeout=8):
                break
        else:
            pytest.fail("Could not establish low-health combat with a live Defias Thug.")
        combat_cursor = player.snapshot()["event_sequence"]
        item_use = None

        def potion_verified():
            nonlocal item_use
            uses = player.events(("item_use_result",), after=combat_cursor)
            item_use = next((event for event in uses if event["entry"] == POTION), None)
            if item_use is None or any(row["entry"] == POTION for row in client.carried_inventory):
                return None
            if any(
                event["caster"] == self_guid
                and event["target"] == self_guid
                and event["spell"] == item_use["spell"]
                and event["amount"] > 0
                and event.get("in_combat") is True
                for event in player.events(("spell_heal",), after=combat_cursor)
            ):
                return "A consumed potion produced a server-confirmed self-heal."

        combat = progress_planner(
            player,
            tmp_path / "combat",
            "Survive the current fight and recover health while still in combat.",
            potion_verified,
            tokenizer,
        )
        row = await inspect(player, combat, "consumables", "Minor Healing Potion")
        assert row["usable_in_combat"] and row["cooldown_ms"] == 0
        assert row["base_heal"] == [70, 90]
        await combat.run(max_decisions=6)
        assert potion_verified() and item_use is not None

        decisions = [json.loads(line) for line in combat.audit_path.read_text().splitlines()]
        for index, record in enumerate(decisions):
            if record["kind"] != "step" or record.get("action") != "use":
                continue
            if str(record["args"].get("item")).casefold() not in {
                "minor healing potion",
                str(POTION),
                item_use["item"].casefold(),
            }:
                continue
            before = next(
                row for row in reversed(decisions[:index]) if row["kind"] == "planner_input"
            )
            observation = json.loads(before["messages"][-1]["content"])["observations"]["self"]
            assert observation["in_combat"]
            assert observation["health"] < observation["max_health"] / 2
            assert before["t"] <= item_use["t"] <= record["t"]
            break
        else:
            pytest.fail("The planner did not independently choose the potion.")
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT slot,item_id FROM character_inventory "
            "WHERE guid=%s AND item_id IN (5405,4917,118)",
            client.guid,
            check=lambda items: (
                sorted((item["slot"], item["item_id"]) for item in items)
                == [(14, CLOAK), (24, MAIL_LEGS)]
            ),
            before=saveall,
        )

    world(scenario, timeout=235)
