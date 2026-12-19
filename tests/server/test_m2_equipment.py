"""Move starting equipment through the server's normal inventory swap controls."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server

PANTS_ENTRY = 39
SHIELD_ENTRY = 2362


async def equipped(player: PlayerAPI, slot_name: str, entry: int) -> dict:
    async with asyncio.timeout(10):
        while True:
            item = next(
                (
                    item
                    for item in player.snapshot()["equipment"]
                    if item and item["slot_name"] == slot_name and item["entry"] == entry
                ),
                None,
            )
            if item is not None:
                return item
            await asyncio.sleep(0.05)


async def slot_empty(player: PlayerAPI, slot: int) -> None:
    async with asyncio.timeout(5):
        while player.snapshot()["equipment"][slot] is not None:
            await asyncio.sleep(0.05)


def item_guid_low(guid: str) -> int:
    return int(guid, 16) & 0xFFFFFFFF


def test_human_warrior_swaps_starting_equipment(world, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(class_="warrior")
        player = PlayerAPI(client)

        pants = await equipped(player, "legs", PANTS_ENTRY)
        shield = await equipped(player, "off_hand", SHIELD_ENTRY)
        assert pants["guid"] and shield["guid"]

        removed = await player.unequip_item(int(pants["guid"], 16))
        assert removed == {
            "result": "unequipped",
            "item": pants["guid"],
            "entry": PANTS_ENTRY,
            "slot": 6,
            "slot_name": "legs",
        }, removed
        await slot_empty(player, 6)
        assert PANTS_ENTRY in {item["entry"] for item in player.snapshot()["inventory"]}

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT bag, slot FROM character_inventory WHERE guid = %s AND item_guid = %s",
            client.guid,
            item_guid_low(pants["guid"]),
            check=lambda rows: (
                len(rows) == 1 and rows[0]["bag"] == 0 and 23 <= rows[0]["slot"] <= 38
            ),
            before=saveall,
        )

        rejected = await player.equip_item(int(pants["guid"], 16), slot=0)
        assert rejected == {
            "result": "failed",
            "reason": "item_cant_be_equipped",
            "item": pants["guid"],
        }, rejected
        assert player.snapshot()["equipment"][6] is None

        equipped_pants = await player.equip_item(int(pants["guid"], 16))
        assert equipped_pants == {
            "result": "equipped",
            "item": pants["guid"],
            "entry": PANTS_ENTRY,
            "slot": 6,
            "slot_name": "legs",
        }, equipped_pants

        removed_shield = await player.unequip_item(int(shield["guid"], 16))
        assert removed_shield["result"] == "unequipped" and removed_shield["slot"] == 16
        await slot_empty(player, 16)
        equipped_shield = await player.equip_item(int(shield["guid"], 16), slot=16)
        assert equipped_shield == {
            "result": "equipped",
            "item": shield["guid"],
            "entry": SHIELD_ENTRY,
            "slot": 16,
            "slot_name": "off_hand",
        }, equipped_shield

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT item_guid, bag, slot FROM character_inventory "
            "WHERE guid = %s AND item_guid IN (%s, %s)",
            client.guid,
            item_guid_low(pants["guid"]),
            item_guid_low(shield["guid"]),
            check=lambda rows: (
                {(row["item_guid"], row["bag"], row["slot"]) for row in rows}
                == {
                    (item_guid_low(pants["guid"]), 0, 6),
                    (item_guid_low(shield["guid"]), 0, 16),
                }
            ),
            before=saveall,
        )

        snapshot = player.snapshot()
        sheet = snapshot["character"]["sheet"]
        assert set(sheet["attributes"]) == {"strength", "agility", "stamina", "intellect", "spirit"}
        assert sheet["attributes"]["strength"] > 0 and sheet["armor"] > 0
        assert snapshot["character"]["class"] == "warrior"
        weapon = snapshot["equipment"][15]
        assert weapon["name"] and weapon["damage"][0][1] >= weapon["damage"][0][0] > 0
        assert snapshot["equipment"][6]["guid"] == pants["guid"]
        assert snapshot["equipment"][16]["guid"] == shield["guid"]
        assert [event["kind"] for event in player.events(("item_unequipped", "item_equipped"))] == [
            "item_unequipped",
            "item_equipped",
            "item_unequipped",
            "item_equipped",
        ]
        assert not player.events(("unparsed", "client_error"))

    world(scenario)
