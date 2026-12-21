"""Real-planner baselines for the Phase 2 character and service scenarios."""

import asyncio
import os

import pytest
from test_m2_equipment import PANTS_ENTRY, SHIELD_ENTRY, equipped, item_guid_low
from test_m2_game_manual import HEARTHSTONE_SPELL, distance
from test_m2_game_manual import at_innkeeper as at_innkeeper
from test_m2_talents import IMPROVED_HEROIC_STRIKE_SPELL, talent_points
from test_m2_talents import warrior_talent_start as warrior_talent_start
from test_m2_trainer import LEARNED_SPELLS
from test_m2_trainer import paladin_trainer_start as paladin_trainer_start
from test_m2_vendor import vendor_start as vendor_start
from test_m2_vendor import water_stack
from test_phase2_planner import run_planner_fixture

from wowswarm.client.journal import Journal
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.fixture(autouse=True)
def scoring():
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 benchmark")


def planner_world(world, scenario):
    world(scenario, timeout=float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"]) + 60)


def test_s1_vendor_cycle(world, settings, tmp_path, vendor_start, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(before_login=vendor_start)
        player = PlayerAPI(client)
        kinds = ("item_bought", "item_sold", "item_bought_back")

        def complete():
            events = player.events(kinds)
            stack = water_stack(player)
            transaction = [(event["kind"], event["entry"], event["count"]) for event in events]
            if (
                transaction == list(zip(kinds, (159, 159, 159), (5, 2, 2), strict=True))
                and stack
                and stack["count"] == 5
                and client.money == 0
            ):
                return "vendor purchase, partial sale and buyback observed"

        async def verify(client):
            bought, sold, returned = player.events(kinds)
            assert [event["kind"] for event in (bought, sold, returned)] == list(kinds)
            assert {row["entry"] for row in (bought, sold, returned)} == {159}
            assert [row["count"] for row in (bought, sold, returned)] == [5, 2, 2]
            assert sold["money_received"] == returned["money_spent"] == 2
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT c.money, COALESCE(SUM(ii.count), 0) AS water FROM characters c "
                "LEFT JOIN character_inventory ci ON ci.guid=c.guid "
                "LEFT JOIN item_instance ii ON ii.guid=ci.item_guid AND ii.item_id=159 "
                "WHERE c.guid=%s GROUP BY c.guid, c.money",
                client.guid,
                before=saveall,
                check=lambda rows: rows == [{"money": 0, "water": 5}],
            )
            return {"money": 0, "water": 5, "units_sold_and_returned": 2}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Buy one bundle of Refreshing Spring Water, sell two units from the stack, "
            "and buy back the two you sold.",
            verify,
            goal_hint=(
                "Brother Danil sells Refreshing Spring Water (item 159) in Northshire. "
                "Use that same item name or ID when selling two units. Buy back the matching "
                "water stack using the GUID observed in buyback. Vendor activity records "
                "the item in each confirmed transaction."
            ),
            scenario_skills=("open_vendor", "buy", "sell", "buy_back"),
            completion_check=complete,
        )

    planner_world(world, scenario)


def test_s2_equipment_round_trip(world, settings, tmp_path, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(class_="warrior")
        player = PlayerAPI(client)
        pants = await equipped(player, "legs", PANTS_ENTRY)
        shield = await equipped(player, "off_hand", SHIELD_ENTRY)
        original_slots = {pants["guid"]: 6, shield["guid"]: 16}
        saved_in_bags = set()

        async def observe(step):
            if step["action"] != "unequip":
                return
            for event in player.events(("item_unequipped",)):
                guid = event["item"]
                if guid not in original_slots or guid in saved_in_bags:
                    continue
                await asyncio.to_thread(
                    eventually,
                    "characters",
                    "SELECT bag, slot FROM character_inventory WHERE guid = %s AND item_guid = %s",
                    client.guid,
                    item_guid_low(guid),
                    before=saveall,
                    check=lambda rows: (
                        len(rows) == 1 and rows[0]["bag"] == 0 and 23 <= rows[0]["slot"] <= 38
                    ),
                )
                saved_in_bags.add(guid)

        def complete():
            if saved_in_bags == original_slots.keys() and all(
                (client.equipment[slot] or {}).get("guid") == guid
                for guid, slot in original_slots.items()
            ):
                return "both original items returned from bags to their slots"

        async def verify(client):
            swapped = player.events(("item_unequipped", "item_equipped"))
            for guid, slot in original_slots.items():
                kinds = [
                    row["kind"] for row in swapped if row["item"] == guid and row["slot"] == slot
                ]
                assert "item_unequipped" in kinds and kinds[-1] == "item_equipped", kinds
            assert saved_in_bags == original_slots.keys()
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT item_guid, bag, slot FROM character_inventory WHERE guid = %s "
                "AND item_guid IN (%s, %s)",
                client.guid,
                *(item_guid_low(guid) for guid in original_slots),
                before=saveall,
                check=lambda rows: (
                    {(row["item_guid"], row["bag"], row["slot"]) for row in rows}
                    == {(item_guid_low(guid), 0, slot) for guid, slot in original_slots.items()}
                ),
            )
            return {"original_slots": original_slots, "saved_in_bags": sorted(saved_in_bags)}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Take off Recruit's Pants and Worn Wooden Shield once each. After both have "
            "been in your bags, wear both again at the same time.",
            verify,
            goal_hint=(
                "Use unequip and check equipment_activity for each item's confirmed removal. "
                "Once both removals are confirmed, use equip without slot on any of the two "
                "items still in your bags. Keep any item that is already back on."
            ),
            scenario_skills=("unequip",),
            observe_step=observe,
            completion_check=complete,
        )

    planner_world(world, scenario)


def test_s4_paladin_training(world, settings, tmp_path, paladin_trainer_start, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(class_="paladin", before_login=paladin_trainer_start)

        def complete():
            if client.spells >= LEARNED_SPELLS and client.money == 0:
                return "all three spells learned and training fees paid"

        async def verify(client):
            assert len(client.journal.query(("spell_trained",))) == 3
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT s.spell, c.money FROM character_spell s JOIN characters c ON c.guid=s.guid "
                "WHERE c.guid=%s AND s.active=1 AND s.disabled=0",
                client.guid,
                before=saveall,
                check=lambda rows: (
                    LEARNED_SPELLS.issubset(row["spell"] for row in rows)
                    and all(row["money"] == 0 for row in rows)
                ),
            )
            return {"learned": sorted(LEARNED_SPELLS), "money": rows[0]["money"]}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Learn the three affordable early Paladin abilities from the class trainer.",
            verify,
            scenario_skills=("open_trainer", "train"),
            completion_check=complete,
        )

    planner_world(world, scenario)


def test_s5_spend_talent_point(
    world, settings, tmp_path, warrior_talent_start, eventually, saveall
):
    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=warrior_talent_start)
        player = PlayerAPI(client)
        await talent_points(player, 1)

        def complete():
            if IMPROVED_HEROIC_STRIKE_SPELL in client.spells:
                return "rank-one Improved Heroic Strike observed"

        async def verify(client):
            [learned] = client.journal.query(("talent_learned",))
            assert learned["spell"] == IMPROVED_HEROIC_STRIKE_SPELL and learned["rank"] == 1
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT spell FROM character_spell WHERE guid=%s AND spell=%s "
                "AND active=1 AND disabled=0",
                client.guid,
                IMPROVED_HEROIC_STRIKE_SPELL,
                before=saveall,
                check=bool,
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT online FROM characters WHERE guid=%s",
                client.guid,
                before=saveall,
                check=lambda rows: rows == [{"online": 0}],
            )
            await client.reconnect()
            assert IMPROVED_HEROIC_STRIKE_SPELL in client.spells
            points = await talent_points(player, 0)
            return {"spell": IMPROVED_HEROIC_STRIKE_SPELL, "points_after_relog": points}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Spend your first warrior talent point on Improved Heroic Strike.",
            verify,
            scenario_skills=("learn_talent",),
            completion_check=complete,
        )

    planner_world(world, scenario)


def test_t8_hearthstone(world, settings, tmp_path, at_innkeeper, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(before_login=at_innkeeper)
        player = PlayerAPI(client)
        decisions = tmp_path / "agent" / "decisions.jsonl"

        def complete():
            home = player.snapshot()["home"]
            if not home:
                return None
            if (
                distance(client.position.rounded(), home["position"]) < 2
                and (
                    client.journal.query(("teleported",))
                    and player.cooldown(HEARTHSTONE_SPELL)["remaining_ms"] > 0
                )
            ):
                return "Hearthstone returned to the bound position and is on cooldown"
            return None

        async def verify(client):
            home = player.snapshot()["home"]
            assert home
            assert distance(client.position.rounded(), home["position"]) < 2
            actions = Journal.load(decisions)
            manual = next(
                row
                for row in actions
                if row.get("action") == "read_manual"
                and row.get("result") == "read manual entry innkeepers_hearthstones"
            )
            launch = next(
                row
                for row in client.journal.query(("spell_launched",))
                if row["spell"] == HEARTHSTONE_SPELL and row["caster"] == f"0x{client.guid:016X}"
            )
            cast = next(
                row
                for row in reversed(client.journal.query(("item_use_result",)))
                if row["spell"] == HEARTHSTONE_SPELL and row["t"] <= launch["t"]
            )
            assert manual["t"] < cast["t"]
            cast_distance = distance(cast["position"], home["position"])
            assert cast_distance >= 8, f"Hearthstone was cast {cast_distance:.1f} yards from home"
            assert any(row["t"] >= launch["t"] for row in client.journal.query(("teleported",)))
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT map, position_x AS x, position_y AS y, position_z AS z "
                "FROM character_homebind WHERE guid=%s",
                client.guid,
                before=saveall,
                check=lambda rows: (
                    len(rows) == 1
                    and rows[0]["map"] == home["map_id"]
                    and distance(rows[0], home["position"]) < 0.1
                ),
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT category, category_expire_time - UNIX_TIMESTAMP() AS remaining "
                "FROM character_spell_cooldown WHERE guid=%s AND spell=%s",
                client.guid,
                HEARTHSTONE_SPELL,
                before=saveall,
                check=lambda rows: (
                    len(rows) == 1
                    and rows[0]["category"] == 89
                    and 3480 <= rows[0]["remaining"] <= 3720
                ),
            )
            return {
                "home": home,
                "cast_distance_yards": round(cast_distance, 1),
                "manual_entry": "innkeepers_hearthstones",
                "cooldown_seconds": 3600,
            }

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Return to your saved Goldshire home by casting your Hearthstone from at least "
            "8 yards away. Set that home with Innkeeper Farley once and read the Hearthstone "
            "rule in the manual before using the item.",
            verify,
            goal_hint=(
                "The home observation is the server's bind point. The bound_innkeeper field "
                "names Innkeeper Farley once confirmed. Read the innkeepers_hearthstones entry. "
                "After reading it, scout away from the bind point. At home_distance_yards of "
                "at least 8, use item Hearthstone with target self and wait for the cast."
            ),
            scenario_skills=("bind_home", "search_manual", "read_manual"),
            completion_check=complete,
        )

    planner_world(world, scenario)
