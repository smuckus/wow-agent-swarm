"""Buy, sell, and buy back an ordinary vendor bundle on disposable accounts."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


def water_stack(player: PlayerAPI) -> dict | None:
    return next((item for item in player.snapshot()["inventory"] if item["entry"] == 159), None)


async def purchase_water(player: PlayerAPI) -> tuple[int, dict]:
    async with asyncio.timeout(10):
        while True:
            vendor = next(
                (
                    unit
                    for unit in player.snapshot()["nearby"]
                    if unit.get("name") == "Brother Danil" and unit.get("is_vendor")
                ),
                None,
            )
            if vendor is not None:
                break
            await asyncio.sleep(0.1)
    guid = int(vendor["guid"], 16)
    catalogue = await player.list_vendor_stock(guid)
    assert catalogue["result"] == "opened", catalogue
    water = next(row for row in catalogue["items"] if row["name"] == "Refreshing Spring Water")
    assert water["available"] is None
    assert water_stack(player) is None
    assert player.snapshot()["character"]["money"] == water["price"]
    bought = await player.buy_item(guid, water["entry"])
    assert bought["result"] == "bought" and bought["count"] == water["bundle_size"], bought
    async with asyncio.timeout(5):
        while not (stack := water_stack(player)) or player.snapshot()["character"]["money"] != 0:
            await asyncio.sleep(0.05)

    denied = await player.buy_item(guid, water["entry"])
    assert denied["result"] == "failed" and denied["reason"] == "not_enough_money", denied
    return guid, stack


@pytest.mark.parametrize("sold_count", [2, 5], ids=["split-stack", "whole-stack"])
def test_vendor_purchase_sale_and_buyback_baseline(world, db, eventually, saveall, sold_count):
    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        # Fund exactly one bundle. All value stays on this disposable account.
        with db("characters").cursor() as cursor:
            cursor.execute(
                "UPDATE characters SET money = 25, position_x = %s, position_y = %s, "
                "position_z = %s WHERE name = %s",
                (-8902.6, -112.72, 82.03, name),
            )

    async def scenario(new_client):
        client = await new_client(before_login=prepare)
        player = PlayerAPI(client)
        vendor, stack = await purchase_water(player)
        assert stack["count"] == 5
        saved_state = (
            "SELECT c.money, COALESCE(SUM(ii.count), 0) AS water "
            "FROM characters c "
            "LEFT JOIN character_inventory ci ON ci.guid = c.guid "
            "LEFT JOIN item_instance ii ON ii.guid = ci.item_guid AND ii.item_id = 159 "
            "WHERE c.name = %s GROUP BY c.guid, c.money"
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            saved_state,
            client.character.name,
            check=lambda rows: rows == [{"money": 0, "water": 5}],
            before=saveall,
        )

        sold = await player.sell_item(int(stack["guid"], 16), vendor, count=sold_count)
        assert sold["result"] == "sold" and sold["count"] == sold_count, sold
        await asyncio.to_thread(
            eventually,
            "characters",
            saved_state,
            client.character.name,
            check=lambda rows: rows == [{"money": sold_count, "water": 5 - sold_count}],
            before=saveall,
        )
        snapshot = player.snapshot()
        assert snapshot["character"]["money"] == sold_count
        (offer,) = snapshot["buyback"]
        assert (offer["entry"], offer["count"], offer["price"]) == (159, sold_count, sold_count)

        returned = await player.buyback_item(int(offer["guid"], 16), vendor)
        assert returned["result"] == "bought_back" and returned["count"] == sold_count, returned
        assert returned["money_spent"] == sold_count
        assert not player.snapshot()["buyback"]
        assert water_stack(player)["count"] == 5
        await asyncio.to_thread(
            eventually,
            "characters",
            saved_state,
            client.character.name,
            check=lambda rows: rows == [{"money": 0, "water": 5}],
            before=saveall,
        )
        assert await player.buyback_item(int(offer["guid"], 16), vendor) == {
            "result": "failed",
            "reason": "item_not_in_buyback",
            "item": offer["guid"],
        }
        assert [
            event["kind"]
            for event in player.events(("item_bought", "item_sold", "item_bought_back"))
        ] == ["item_bought", "item_sold", "item_bought_back"]
        assert not player.events(("unparsed", "client_error"))

    world(scenario)
