import asyncio
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.items import PLAYER_INVENTORY_FIELD
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.config import ServerSettings

AUCTIONEER = 0xF13000025B000001
ITEM = 0x4000000000000010


def set_guid(fields, field, guid):
    fields[field] = guid & 0xFFFFFFFF
    fields[field + 1] = guid >> 32


class FakeConnection:
    def __init__(self):
        self.sent = []

    def send(self, opcode, body=b""):
        self.sent.append((opcode, body))

    async def drain(self):
        return None


def auction_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    me = WorldObject(1, "player", {F.PLAYER_FIELD_COINAGE: 1000})
    client.objects.objects[1] = me
    set_guid(me.fields, PLAYER_INVENTORY_FIELD + 25 * 2, ITEM)
    client.objects.objects[ITEM] = WorldObject(
        ITEM, "item", {F.OBJECT_ENTRY: 25, F.ITEM_STACK_COUNT: 1}
    )
    client.objects.objects[AUCTIONEER] = WorldObject(
        AUCTIONEER,
        "creature",
        {F.UNIT_NPC_FLAGS: 0x1000, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(2, 0, 0),
        name="Auctioneer Jaxon",
    )
    client._item_info[25] = {"name": "Worn Shortsword"}
    client._item_info[117] = {"name": "Tough Jerky"}
    client.conn = FakeConnection()
    return client


def auction_list(*items):
    return wm.SMSG_AUCTION_LIST_RESULT(auctions=list(items), total_amount_of_auctions=len(items))


def auction_item(**overrides):
    values = {
        "id": 42,
        "item": 25,
        "item_enchantment": 0,
        "item_random_property_id": 0,
        "item_suffix_factor": 0,
        "item_count": 1,
        "item_charges": 0,
        "item_owner": 2,
        "start_bid": 50,
        "minimum_bid": 0,
        "buyout_amount": 100,
        "time_left": 3_600_000,
        "highest_bidder": 0,
        "highest_bid": 0,
    }
    values.update(overrides)
    return wm.AuctionListItem(**values)


def command_result(auction_id, action, result=None, result2=None):
    return SimpleNamespace(
        name="SMSG_AUCTION_COMMAND_RESULT",
        message=wm.SMSG_AUCTION_COMMAND_RESULT(
            auction_id=auction_id, action=action, result=result, result2=result2
        ),
    )


def test_auction_packets_round_trip_with_protocol_readers():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.guid_body(AUCTIONEER))
        reader.feed_eof()
        hello = await wm.MSG_AUCTION_HELLO_Client.read(reader, 0)
        assert hello.auctioneer == AUCTIONEER and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.auction_sell_item(AUCTIONEER, ITEM, 50, 100, 480))
        reader.feed_eof()
        sell = await wm.CMSG_AUCTION_SELL_ITEM.read(reader, 0)
        assert (sell.auctioneer, sell.item, sell.starting_bid, sell.buyout) == (
            AUCTIONEER,
            ITEM,
            50,
            100,
        )
        assert sell.auction_duration_in_minutes == 480 and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(
            packets.auction_list_items(
                AUCTIONEER,
                start=50,
                name="Sword",
                min_level=1,
                max_level=60,
                item_slot=21,
                main_category=2,
                sub_category=7,
                quality=wm.ItemQuality.RARE.value,
                usable=1,
            )
        )
        reader.feed_eof()
        listing = await wm.CMSG_AUCTION_LIST_ITEMS.read(reader, 0)
        assert (listing.auctioneer, listing.list_start_item, listing.searched_name) == (
            AUCTIONEER,
            50,
            "Sword",
        )
        assert (listing.minimum_level, listing.maximum_level, listing.auction_slot_id) == (
            1,
            60,
            21,
        )
        assert (listing.auction_main_category, listing.auction_sub_category) == (2, 7)
        assert listing.auction_quality == wm.ItemQuality.RARE and listing.usable == 1
        assert reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.auction_list_owner_items(AUCTIONEER, 10))
        reader.feed_eof()
        owner = await wm.CMSG_AUCTION_LIST_OWNER_ITEMS.read(reader, 0)
        assert (owner.auctioneer, owner.list_from) == (AUCTIONEER, 10) and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.auction_list_bidder_items(AUCTIONEER, 5, [42, 43]))
        reader.feed_eof()
        bidder = await wm.CMSG_AUCTION_LIST_BIDDER_ITEMS.read(reader, 0)
        assert (bidder.auctioneer, bidder.start_from_page, bidder.outbid_item_ids) == (
            AUCTIONEER,
            5,
            [42, 43],
        )
        assert reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.auction_place_bid(AUCTIONEER, 42, 100))
        reader.feed_eof()
        bid = await wm.CMSG_AUCTION_PLACE_BID.read(reader, 0)
        assert (bid.auctioneer, bid.auction_id, bid.price) == (AUCTIONEER, 42, 100)
        assert reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.auction_remove_item(AUCTIONEER, 42))
        reader.feed_eof()
        remove = await wm.CMSG_AUCTION_REMOVE_ITEM.read(reader, 0)
        assert (remove.auctioneer, remove.auction_id) == (AUCTIONEER, 42)
        assert reader.at_eof()

    asyncio.run(scenario())


def test_open_auction_and_search_map_server_listings():
    async def scenario():
        client = auction_client()
        assert client.nearby(5)[0]["is_auctioneer"] is True
        requests = []

        async def request(opcode, body, predicate, timeout):
            requests.append((opcode, body))
            if opcode == packets.MSG_AUCTION_HELLO:
                packet = SimpleNamespace(
                    name="MSG_AUCTION_HELLO_Server",
                    message=SimpleNamespace(
                        auctioneer=AUCTIONEER, auction_house=wm.AuctionHouse.STORMWIND
                    ),
                )
            else:
                packet = SimpleNamespace(
                    name="SMSG_AUCTION_LIST_RESULT",
                    message=auction_list(
                        auction_item(),
                        auction_item(
                            id=43,
                            item=117,
                            item_count=4,
                            highest_bid=55,
                            minimum_bid=5,
                            buyout_amount=0,
                        ),
                    ),
                )
            assert predicate(packet)
            return packet

        client._request = request
        opened = await client.open_auction(AUCTIONEER)
        assert opened == {
            "result": "opened",
            "guid": AUCTIONEER,
            "auctioneer": "0xF13000025B000001",
            "house": "stormwind",
            "house_id": 1,
        }
        found = await client.list_auctions(AUCTIONEER, "Sword")
        assert found["result"] == "found" and found["total"] == 2
        assert found["auctions"][0]["name"] == "Worn Shortsword"
        assert found["auctions"][0]["next_bid"] == 50 and found["auctions"][0]["buyout"] == 100
        assert found["auctions"][1]["name"] == "Tough Jerky"
        assert found["auctions"][1]["current_bid"] == 55 and found["auctions"][1]["next_bid"] == 60
        assert requests == [
            (packets.MSG_AUCTION_HELLO, packets.guid_body(AUCTIONEER)),
            (
                packets.CMSG_AUCTION_LIST_ITEMS,
                packets.auction_list_items(AUCTIONEER, name="Sword"),
            ),
        ]
        assert client.journal.query(["auction_opened", "auction_list"])[-1]["total"] == 2

    asyncio.run(scenario())


def test_sell_auction_item_waits_for_removal_and_reports_the_deposit():
    async def scenario():
        client = auction_client()
        client.auction_house = {
            "guid": AUCTIONEER,
            "auctioneer": "0xF13000025B000001",
            "house": "stormwind",
            "house_id": 1,
        }
        sent = []

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            me = client.objects.get(1)
            set_guid(me.fields, PLAYER_INVENTORY_FIELD + 25 * 2, 0)
            me.fields[F.PLAYER_FIELD_COINAGE] = 999
            packet = command_result(
                42, wm.AuctionCommandAction.STARTED, result2=wm.AuctionCommandResultTwo.OK
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.sell_auction_item(AUCTIONEER, ITEM, 50, 100, 480)
        assert sent == [
            (
                packets.CMSG_AUCTION_SELL_ITEM,
                packets.auction_sell_item(AUCTIONEER, ITEM, 50, 100, 480),
            )
        ]
        assert result == {
            "result": "listed",
            "auction_id": 42,
            "item": "0x4000000000000010",
            "entry": 25,
            "count": 1,
            "starting_bid": 50,
            "buyout": 100,
            "duration_minutes": 480,
            "deposit_paid": 1,
        }
        assert 42 in client._auction_listings
        assert client.journal.query(["auction_listed"])[-1]["deposit_paid"] == 1

    asyncio.run(scenario())


def test_bid_buyout_and_cancel_map_results_and_update_local_auction_state():
    async def scenario():
        client = auction_client()
        client.auction_house = {
            "guid": AUCTIONEER,
            "auctioneer": "0xF13000025B000001",
            "house": "stormwind",
            "house_id": 1,
        }
        client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 150
        client._auction_listings[42] = {
            "auction_id": 42,
            "buyout": 100,
            "current_bid": 0,
            "highest_bidder": None,
        }
        sent = []
        balances = [100, 50]

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            if opcode == packets.CMSG_AUCTION_PLACE_BID:
                client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = balances.pop(0)
                packet = command_result(
                    42, wm.AuctionCommandAction.BID_PLACED, result=wm.AuctionCommandResult.OK
                )
            else:
                packet = command_result(
                    42, wm.AuctionCommandAction.REMOVED, result2=wm.AuctionCommandResultTwo.OK
                )
            assert predicate(packet)
            return packet

        client._request = request
        bid = await client.bid_auction(AUCTIONEER, 42, 50)
        assert bid == {
            "result": "bid_placed",
            "auction_id": 42,
            "price": 50,
            "money_spent": 50,
        }
        assert client._auction_bids[42] == 50
        assert client._auction_listings[42]["highest_bidder"] == "0x0000000000000001"

        bought = await client.bid_auction(AUCTIONEER, 42, 100)
        assert bought == {
            "result": "bought_out",
            "auction_id": 42,
            "price": 100,
            "money_spent": 50,
        }
        assert 42 not in client._auction_listings and 42 not in client._auction_bids

        client._auction_listings[43] = {"auction_id": 43}
        removed = await client.cancel_auction(AUCTIONEER, 43)
        assert removed == {"result": "removed", "auction_id": 43}
        assert 43 not in client._auction_listings
        assert sent == [
            (packets.CMSG_AUCTION_PLACE_BID, packets.auction_place_bid(AUCTIONEER, 42, 50)),
            (packets.CMSG_AUCTION_PLACE_BID, packets.auction_place_bid(AUCTIONEER, 42, 100)),
            (packets.CMSG_AUCTION_REMOVE_ITEM, packets.auction_remove_item(AUCTIONEER, 43)),
        ]

    asyncio.run(scenario())


def test_auction_errors_and_validation_stay_structured():
    async def scenario():
        client = auction_client()
        requests = []

        async def request(*args):
            requests.append(args)
            raise AssertionError("no request should be sent")

        client._request = request
        assert (await client.open_auction(999))["reason"] == "auctioneer_not_visible"
        client.conn = None
        assert (await client.open_auction(AUCTIONEER))["reason"] == "not_connected"
        client.conn = FakeConnection()
        assert (await client.list_auctions(AUCTIONEER))["reason"] == "auction_not_open"

        client.objects.get(AUCTIONEER).position = Position(6, 0, 0)
        assert (await client.open_auction(AUCTIONEER))["reason"] == "auctioneer_out_of_range"
        client.objects.get(AUCTIONEER).position = Position(2, 0, 0)
        client.auction_house = {"guid": AUCTIONEER}
        assert (await client.sell_auction_item(AUCTIONEER, ITEM, 50, 40))["reason"] == (
            "invalid_price"
        )
        assert (await client.sell_auction_item(AUCTIONEER, ITEM, 50, 100, 60))["reason"] == (
            "invalid_duration"
        )
        assert (await client.list_auctions(AUCTIONEER, start=-1))["reason"] == "invalid_filter"
        client._auction_listings[42] = {"buyout": 100, "current_bid": 0, "highest_bidder": None}
        client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 10
        assert (await client.bid_auction(AUCTIONEER, 42, 50))["reason"] == "not_enough_money"
        client._auction_listings[42].update(
            current_bid=51, highest_bidder="0x0000000000000001"
        )
        client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 99
        result = await client.bid_auction(AUCTIONEER, 42, 100)
        assert result["reason"] == "not_enough_money" and result["minimum_balance"] == 100
        assert requests == []

    asyncio.run(scenario())


def test_auction_notifications_are_journaled():
    client = auction_client()
    client._on_SMSG_AUCTION_OWNER_NOTIFICATION(
        wm.SMSG_AUCTION_OWNER_NOTIFICATION(42, 50, 5, 2, 25, 0)
    )
    client._on_SMSG_AUCTION_BIDDER_NOTIFICATION(
        wm.SMSG_AUCTION_BIDDER_NOTIFICATION(wm.AuctionHouse.STORMWIND, 42, 2, 1, 0, 25, 0)
    )
    client._on_SMSG_AUCTION_REMOVED_NOTIFICATION(wm.SMSG_AUCTION_REMOVED_NOTIFICATION(42, 25, 0))
    assert [
        event["kind"]
        for event in client.journal.query(
            [
                "auction_owner_notification",
                "auction_bidder_notification",
                "auction_removed_notification",
            ]
        )
    ] == [
        "auction_owner_notification",
        "auction_bidder_notification",
        "auction_removed_notification",
    ]
