"""Trade through the Stormwind auction house and collect both mail outcomes."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server

SWORD_ENTRY = 25
JERKY_ENTRY = 117
SELLER_DEPOSIT = 1
STARTING_BID = 50
BUYOUT = 100
BUYER_FUNDING = STARTING_BID + BUYOUT
BUYER_REMAINDER = BUYER_FUNDING - BUYOUT
AUCTION_CUT = 5
SELLER_PROCEEDS = BUYOUT + SELLER_DEPOSIT - AUCTION_CUT


@pytest.fixture
def at_auctioneer(query, eventually):
    auctioneer = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = 'Auctioneer Jaxon' AND c.map = 0 LIMIT 1",
    )[0]
    mailbox = query(
        "mangos",
        "SELECT g.guid AS guid, g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE t.type = 19 AND g.map = 0 ORDER BY "
        "POW(g.position_x + 8814.55, 2) + POW(g.position_y - 660.315, 2) LIMIT 1",
    )[0]

    def prepare(name, money):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET money = %s, position_x = %s, position_y = %s, "
            "position_z = %s WHERE name = %s",
            money,
            auctioneer["x"] + 1.5,
            auctioneer["y"],
            auctioneer["z"],
            name,
        )

    return prepare, mailbox


async def observed_auctioneer(player: PlayerAPI) -> int:
    async with asyncio.timeout(10):
        while True:
            auctioneer = next(
                (
                    unit
                    for unit in player.snapshot()["nearby"]
                    if unit.get("name") == "Auctioneer Jaxon" and unit.get("is_auctioneer")
                ),
                None,
            )
            if auctioneer is not None:
                return int(auctioneer["guid"], 16)
            await asyncio.sleep(0.05)


async def observed_mailbox(player: PlayerAPI) -> int:
    async with asyncio.timeout(10):
        while True:
            mailbox = next(
                (unit for unit in player.snapshot()["nearby"] if unit.get("gameobject_type") == 19),
                None,
            )
            if mailbox is not None:
                return int(mailbox["guid"], 16)
            await asyncio.sleep(0.05)


async def wait_for_event(player: PlayerAPI, kind: str) -> dict:
    async with asyncio.timeout(10):
        while True:
            events = player.events((kind,))
            if events:
                return events[-1]
            await asyncio.sleep(0.05)


def carried_item(player: PlayerAPI, entry: int) -> dict | None:
    return next(
        (item for item in player.snapshot()["inventory"] if item["entry"] == entry),
        None,
    )


def test_auction_browse_bid_buyout_cancel_and_mail(world, eventually, saveall, at_auctioneer):
    prepare, mailbox_spawn = at_auctioneer

    async def scenario(new_client):
        # R28: all funded copper stays on these disposable accounts. The normal
        # auction cut is consumed, proceeds stay on the seller, and teardown deletes both.
        seller_client = await new_client(before_login=lambda name: prepare(name, SELLER_DEPOSIT))
        # VMaNGOS requires the full buyout price on hand even when raising an
        # existing bid, so this disposable buyer carries both the bid and the
        # buyout price; the remainder is removed with the account at teardown.
        buyer_client = await new_client(before_login=lambda name: prepare(name, BUYER_FUNDING))
        seller = PlayerAPI(seller_client)
        buyer = PlayerAPI(buyer_client)

        sword = next(
            item for item in seller.snapshot()["equipment"] if item and item["entry"] == SWORD_ENTRY
        )
        assert (await seller.unequip_item(int(sword["guid"], 16)))["result"] == "unequipped"
        sword = carried_item(seller, SWORD_ENTRY)
        jerky = carried_item(seller, JERKY_ENTRY)
        assert sword is not None and jerky is not None

        auctioneer = await observed_auctioneer(seller)
        opened = await seller.open_auction(auctioneer)
        assert opened["result"] == "opened" and opened["house"] == "stormwind", opened

        listed = await seller.sell_auction_item(
            auctioneer, int(sword["guid"], 16), STARTING_BID, BUYOUT, 480
        )
        assert listed["result"] == "listed" and listed["deposit_paid"] == SELLER_DEPOSIT, listed
        assert seller.snapshot()["character"]["money"] == 0
        sword_auction = listed["auction_id"]

        cancelled_listing = await seller.sell_auction_item(
            auctioneer, int(jerky["guid"], 16), 5, 10, 120
        )
        assert cancelled_listing["result"] == "listed" and cancelled_listing["deposit_paid"] == 0
        cancelled = await seller.cancel_auction(auctioneer, cancelled_listing["auction_id"])
        assert cancelled == {"result": "removed", "auction_id": cancelled_listing["auction_id"]}
        own = await seller.list_my_auctions(auctioneer)
        assert [row["auction_id"] for row in own["auctions"]] == [sword_auction]

        assert (await buyer.open_auction(auctioneer))["result"] == "opened"
        found = await buyer.list_auctions(auctioneer, "Worn Shortsword")
        assert found["result"] == "found", found
        offer = next(row for row in found["auctions"] if row["auction_id"] == sword_auction)
        assert offer["auction_id"] == sword_auction and offer["item"] == SWORD_ENTRY
        assert offer["name"] == "Worn Shortsword"
        assert offer["starting_bid"] == STARTING_BID and offer["buyout"] == BUYOUT
        assert offer["owner"] == seller.snapshot()["character"]["guid"]
        assert offer["current_bid"] == 0 and offer["next_bid"] == STARTING_BID

        bid = await buyer.bid_auction(str(auctioneer), str(sword_auction), STARTING_BID)
        assert bid == {
            "result": "bid_placed",
            "auction_id": sword_auction,
            "price": STARTING_BID,
            "money_spent": STARTING_BID,
        }
        assert buyer.snapshot()["character"]["money"] == BUYOUT
        owner_notice = await wait_for_event(seller, "auction_owner_notification")
        assert owner_notice["auction_id"] == sword_auction and owner_notice["bid"] == STARTING_BID

        bought = await buyer.bid_auction(auctioneer, sword_auction, BUYOUT)
        assert bought == {
            "result": "bought_out",
            "auction_id": sword_auction,
            "price": BUYOUT,
            "money_spent": BUYOUT - STARTING_BID,
        }
        assert buyer.snapshot()["character"]["money"] == BUYER_REMAINDER
        await wait_for_event(buyer, "auction_bidder_notification")
        remaining = await buyer.list_auctions(auctioneer, "Worn Shortsword")
        assert all(row["auction_id"] != sword_auction for row in remaining["auctions"])

        moved = await asyncio.gather(
            seller.move_to(mailbox_spawn["x"], mailbox_spawn["y"], mailbox_spawn["z"]),
            buyer.move_to(mailbox_spawn["x"], mailbox_spawn["y"], mailbox_spawn["z"]),
        )
        assert all(result["result"] == "arrived" for result in moved), moved
        seller_box = await observed_mailbox(seller)
        buyer_box = await observed_mailbox(buyer)

        seller_inbox = await seller.mailbox(seller_box)
        money_mail = next(
            mail for mail in seller_inbox["mails"] if mail["money"] == SELLER_PROCEEDS
        )
        assert (await seller.take_mail_money(money_mail["id"]))["result"] == "done"
        returned_mail = next(
            mail
            for mail in seller_inbox["mails"]
            if mail["item"] == JERKY_ENTRY and mail["item_stack_size"] == 4
        )
        assert (await seller.take_mail_item(returned_mail["id"]))["result"] == "done"

        buyer_inbox = await buyer.mailbox(buyer_box)
        item_mail = next(
            mail
            for mail in buyer_inbox["mails"]
            if mail["item"] == SWORD_ENTRY and mail["item_stack_size"] == 1
        )
        assert (await buyer.take_mail_item(item_mail["id"]))["result"] == "done"

        async with asyncio.timeout(5):
            while (
                seller.snapshot()["character"]["money"] != SELLER_PROCEEDS
                or carried_item(seller, JERKY_ENTRY) is None
                or carried_item(buyer, SWORD_ENTRY) is None
            ):
                await asyncio.sleep(0.05)
        assert carried_item(seller, JERKY_ENTRY)["count"] == 4

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT guid, money FROM characters WHERE guid IN (%s, %s) ORDER BY guid",
            seller_client.guid,
            buyer_client.guid,
            check=lambda rows: (
                sorted(row["money"] for row in rows) == [BUYER_REMAINDER, SELLER_PROCEEDS]
            ),
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT id FROM auction WHERE id IN (%s, %s)",
            sword_auction,
            cancelled_listing["auction_id"],
            check=lambda rows: rows == [],
            before=saveall,
        )
        assert (
            seller.events(("auction_cancelled",))[-1]["auction_id"]
            == cancelled_listing["auction_id"]
        )
        assert buyer.events(("auction_bought_out",))[-1]["auction_id"] == sword_auction
        assert not seller.events(("unparsed", "client_error"))
        assert not buyer.events(("unparsed", "client_error"))

    world(scenario)
