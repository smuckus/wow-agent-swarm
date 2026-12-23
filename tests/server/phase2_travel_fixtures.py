"""Single-character Tier 1 travel comparators for the Phase 2 manifest."""

import asyncio
from functools import partial

from test_m2_travel_graph import (
    FLIGHT_COST,
    SENTINEL_HILL,
    SENTINEL_HILL_NODE,
    SIGN_NAME,
    STORMWIND_NODE,
    TOTAL_FLIGHT_COST,
    distance,
    taxi_mask_has_node,
)

from wowswarm.player import PlayerAPI


async def move(player, position):
    moved = await player.move_to(*(position[key] for key in ("x", "y", "z")))
    assert moved["result"] == "arrived", moved


async def saved_position(client, eventually, saveall, target, tolerance):
    [row] = await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT map, money, health, known_taxi_mask, position_x AS x, "
        "position_y AS y, position_z AS z FROM characters WHERE guid = %s",
        client.guid,
        timeout=15,
        before=saveall,
        check=lambda rows: (
            len(rows) == 1
            and rows[0]["map"] == 0
            and rows[0]["health"] > 0
            and distance(rows[0], target) <= tolerance
        ),
    )
    assert row["map"] == 0 and row["health"] > 0
    assert distance(row, target) <= tolerance
    return row


async def observed(player, predicate):
    async with asyncio.timeout(15):
        while True:
            for unit in player.snapshot(radius=80)["nearby"]:
                if predicate(unit):
                    return unit
            await asyncio.sleep(0.15)


def guard_and_sign(world, eventually, saveall, travel_graph_setup):
    fixture = travel_graph_setup

    async def scenario(new_client):
        client = await new_client(
            class_="warrior",
            before_login=partial(fixture["prepare"], start=fixture["guard_floor"], money=0),
        )
        player = PlayerAPI(client)
        assert player.plan_travel(SIGN_NAME)["result"] == "unknown_destination"

        guard = await observed(
            player, lambda unit: int(unit["guid"], 16) & 0xFFFFFF == fixture["guard_guid"]
        )
        for _ in range(5):
            if guard["distance"] <= 5:
                break
            await move(player, guard["position"])
            guard = await observed(player, lambda unit, guid=guard["guid"]: unit["guid"] == guid)
        assert guard["distance"] <= 5
        guid = int(guard["guid"], 16)
        await saved_position(client, eventually, saveall, guard["position"], 5)
        menu = await player.talk_to(guid)
        tram = next(option for option in menu["options"] if "tram" in option["message"].casefold())
        selected = await player.choose_dialog_option(guid, int(tram["id"]))
        assert selected["result"] == "opened", selected
        clue = player.travel_connection(f"tram:npc:{guid}:service")
        assert {"npc_gossip_option", "npc_gossip_poi"} <= set(clue["sources"])
        assert player.events(("gossip_poi",))

        point = {**fixture["sign_floor"], "x": fixture["sign_floor"]["x"] + 2}
        await move(player, point)
        await saved_position(client, eventually, saveall, fixture["sign_floor"], 5)
        async with asyncio.timeout(15):
            while True:
                sign_clues = [
                    edge
                    for edge in player.travel_graph()["connections"]
                    if any(
                        fact["source"] == "world_sign"
                        and fact.get("details", {}).get("name") == SIGN_NAME
                        for fact in edge["evidence"]
                    )
                ]
                if sign_clues:
                    break
                await asyncio.sleep(0.15)
        assert all(edge["status"] != "verified" for edge in sign_clues)
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=600)


def unseeded_taxi_round_trip(world, query, eventually, saveall, travel_graph_setup):
    fixture = travel_graph_setup

    def prepare(name):
        fixture["prepare"](name, start=fixture["start_spot"], money=TOTAL_FLIGHT_COST)
        query(
            "characters",
            "UPDATE characters SET known_taxi_mask = %s WHERE name = %s",
            "0 0 0 0 0 0 0 0",
            name,
        )

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=prepare)
        player = PlayerAPI(client)
        assert not player.travel_graph(mode="flight")["connections"]
        initial = await saved_position(client, eventually, saveall, fixture["start_spot"], 5)
        assert initial["money"] == TOTAL_FLIGHT_COST
        assert all(
            not taxi_mask_has_node(initial["known_taxi_mask"], node)
            for node in (STORMWIND_NODE, SENTINEL_HILL_NODE)
        )

        stormwind = fixture["flightmaster_floor"]
        hill = fixture["westfall_flightmaster_floor"]
        await move(player, stormwind)
        dungar = await observed(
            player,
            lambda unit: unit.get("is_flightmaster") and unit.get("name") == "Dungar Longdrink",
        )
        opened = await player.flight_map(int(dungar["guid"], 16))
        assert opened["current_node"] == STORMWIND_NODE

        # Unlock Sentinel Hill by walking to its flight master on the same character.
        await move(player, fixture["westfall_boundary"])
        await move(player, hill)
        westfall = await observed(
            player,
            lambda unit: (
                unit.get("is_flightmaster")
                and int(unit["guid"], 16) & 0xFFFFFF == fixture["westfall_flightmaster_guid"]
            ),
        )
        for master, source, destination, landing, balance in (
            (westfall, SENTINEL_HILL_NODE, STORMWIND_NODE, stormwind, FLIGHT_COST),
            (dungar, STORMWIND_NODE, SENTINEL_HILL_NODE, SENTINEL_HILL, 0),
        ):
            guid = int(master["guid"], 16)
            opened = await player.flight_map(guid)
            assert opened["current_node"] == source
            assert any(row["node"] == destination for row in opened["destinations"])
            edge_id = f"flight:{source}->{destination}"
            assert player.travel_connection(edge_id)["status"] == "observed"
            result = await player.fly_to(guid, destination)
            assert result["result"] == "arrived", result
            verified = player.travel_connection(edge_id)
            assert verified["status"] == "verified" and verified["sources"]
            final = await saved_position(client, eventually, saveall, landing, 6)
            assert final["money"] == balance
            assert all(
                taxi_mask_has_node(final["known_taxi_mask"], node)
                for node in (STORMWIND_NODE, SENTINEL_HILL_NODE)
            )
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=1800)
