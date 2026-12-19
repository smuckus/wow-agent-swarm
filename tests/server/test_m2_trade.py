"""Inspect and trade through two nearby clients, with server-confirmed settlement."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


def test_inspect_and_trade_between_disposable_characters(world, query, eventually, saveall):
    allowance = 5

    def fund_buyer(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        # The only funded money moves to another disposable character.
        query("characters", "UPDATE characters SET money = %s WHERE name = %s", allowance, name)

    async def scenario(new_client):
        seller = await new_client(class_="mage")
        buyer = await new_client(class_="warrior", before_login=fund_buyer)
        selling = PlayerAPI(seller)
        buying = PlayerAPI(buyer)
        assert await buyer.wait_until(
            lambda: any(unit["guid"] == f"0x{seller.guid:016X}" for unit in buyer.nearby(10))
        )
        result = await buying.inspect(seller.guid)
        assert result["result"] == "inspected", result
        assert result["player"]["class"] == "mage"
        assert result["player"]["race"] == "human"
        equipped = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT item_id FROM character_inventory WHERE guid = %s AND bag = 0 AND slot < 19",
            seller.guid,
            before=saveall,
        )
        assert {item["entry"] for item in result["equipment"]} == {
            item["item_id"] for item in equipped
        }
        assert (await buying.inspect(0))["reason"] == "player_not_nearby"

        def with_water():
            return next(
                (item for item in selling.snapshot()["inventory"] if item["entry"] == 159), None
            )

        assert await seller.wait_until(with_water)
        water = with_water()
        assert water["count"] > 0
        assert (await buying.request_trade(seller.guid))["result"] == "sent"
        assert await seller.wait_until(lambda: (seller.trade or {}).get("state") == "incoming")
        assert (await selling.open_trade())["result"] == "opened"
        assert await buyer.wait_until(lambda: (buyer.trade or {}).get("state") == "open")
        stale_revision = buyer.trade["revision"]
        assert (await selling.offer_trade_item(0, int(water["guid"], 16)))["result"] == "sent"
        assert (await buying.offer_trade_money(allowance))["result"] == "sent"
        assert await buyer.wait_until(lambda: (buyer.trade or {}).get("their_items"))
        assert buyer.trade["their_items"][0]["entry"] == water["entry"]
        assert buyer.trade["their_items"][0]["count"] == water["count"]
        assert await seller.wait_until(lambda: (seller.trade or {}).get("their_money") == allowance)
        assert (await buying.accept_trade(stale_revision))["reason"] == "offer_changed"

        async def accept(player):
            async with asyncio.timeout(5):
                while True:
                    result = await player.accept_trade(player.snapshot()["trade"]["revision"])
                    if result.get("reason") != "back_to_trade":
                        return result
                    await asyncio.sleep(0.25)

        assert (await accept(selling))["result"] == "accepted"
        assert await buyer.wait_until(lambda: (buyer.trade or {}).get("their_accepted"))
        assert (await accept(buying))["result"] == "completed"
        assert await seller.wait_until(lambda: seller.trade is None)
        assert selling.events(("trade_completed",)) and buying.events(("trade_completed",))

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT guid, money FROM characters WHERE guid IN (%s, %s)",
            seller.guid,
            buyer.guid,
            check=lambda rows: (
                {row["guid"]: row["money"] for row in rows}
                == {
                    seller.guid: allowance,
                    buyer.guid: 0,
                }
            ),
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT guid, item_id FROM character_inventory WHERE item_guid = %s",
            int(water["guid"], 16) & 0xFFFFFFFF,
            check=lambda rows: rows == [{"guid": buyer.guid, "item_id": water["entry"]}],
        )
        for player in (selling, buying):
            assert not player.events(("unparsed", "client_error"))

    world(scenario)
