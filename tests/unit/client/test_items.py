import asyncio
import struct
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.items import ItemQueryResponse, SellItemResponse
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.config import ServerSettings


def set_guid(fields, field, guid):
    fields[field] = guid & 0xFFFFFFFF
    fields[field + 1] = guid >> 32


def item_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    me = WorldObject(1, "player")
    client.objects.objects[1] = me

    backpack = 0x4000000000000010
    bag = 0x4000000000000011
    nested = 0x4000000000000012
    equipment = 0x4000000000000013
    set_guid(me.fields, 486 + 24 * 2, backpack)
    set_guid(me.fields, 486 + 19 * 2, bag)
    set_guid(me.fields, 486 + 0 * 2, equipment)
    client.objects.objects[backpack] = WorldObject(
        backpack, "item", {F.OBJECT_ENTRY: 117, F.ITEM_STACK_COUNT: 3}
    )
    bag_obj = WorldObject(bag, "container", {F.OBJECT_ENTRY: 4500})
    bag_obj.fields[int(F.CONTAINER_NUM_SLOTS)] = 4
    set_guid(bag_obj.fields, int(F.CONTAINER_SLOT_1) + 2 * 2, nested)
    client.objects.objects[bag] = bag_obj
    client.objects.objects[nested] = WorldObject(
        nested, "item", {F.OBJECT_ENTRY: 159, F.ITEM_STACK_COUNT: 5}
    )
    client.objects.objects[equipment] = WorldObject(
        equipment,
        "item",
        {F.OBJECT_ENTRY: 25, F.ITEM_DURABILITY: 7, F.ITEM_MAXDURABILITY: 20},
    )
    return client, backpack, nested, equipment


def test_use_item_packet_round_trips_without_and_with_a_unit_target():
    async def scenario():
        for target in (None, 0x0000000000000014):
            reader = asyncio.StreamReader()
            reader.feed_data(packets.use_item(255, 24, 0, target))
            reader.feed_eof()
            use = await wm.CMSG_USE_ITEM.read(reader, 0)
            assert use.bag_index == 255 and use.bag_slot == 24
            assert use.spell_index == 0 and use.targets.unit_target == target
            assert reader.at_eof()

        target = 0x0000000000000020
        body = packets.use_item(
            255,
            24,
            0,
            target,
            target_flags=packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED,
        )
        assert body == struct.pack("<BBBH", 255, 24, 0, 0x4800) + packets.pack_guid(target)

    asyncio.run(scenario())


def test_repair_items_discovers_repairer_and_waits_for_durability_and_money():
    async def scenario():
        client, backpack, _, equipment = item_client()
        client.objects.get(backpack).fields[int(F.ITEM_DURABILITY)] = 10
        client.objects.get(backpack).fields[int(F.ITEM_MAXDURABILITY)] = 20
        client.objects.get(equipment).fields[int(F.ITEM_DURABILITY)] = 0
        client.objects.get(equipment).fields[int(F.ITEM_MAXDURABILITY)] = 20
        client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 35
        repairer = WorldObject(
            0x4000000000000020,
            "creature",
            {F.UNIT_NPC_FLAGS: 0x4000, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(3, 0, 0),
            name="Smith",
        )
        client.objects.objects[repairer.guid] = repairer
        sent = []

        def send(opcode, body):
            sent.append((opcode, body))
            assert body == packets.repair_item(repairer.guid, 0)
            client.objects.get(backpack).fields[int(F.ITEM_DURABILITY)] = 20
            client.objects.get(equipment).fields[int(F.ITEM_DURABILITY)] = 20
            client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 10

        async def drain():
            return None

        client.conn = SimpleNamespace(send=send, drain=drain)
        repairers = [unit for unit in client.nearby(10) if unit.get("can_repair")]
        assert [unit["name"] for unit in repairers] == ["Smith"]

        result = await client.repair_items()

        assert result["result"] == "repaired"
        assert result["vendor"] == "0x4000000000000020"
        assert result["repaired_count"] == 2 and result["remaining_count"] == 0
        assert result["money_spent"] == 25
        assert {item["entry"] for item in result["repaired"]} == {25, 117}
        assert all(item["durability"] == 20 for item in result["repaired"])
        assert all(item["broken"] is False for item in result["repaired"])
        assert sent == [(packets.CMSG_REPAIR_ITEM, packets.repair_item(repairer.guid, 0))]
        assert client.journal.query(["items_repaired"])[-1]["money_spent"] == 25

    asyncio.run(scenario())


def test_repair_item_reports_range_equipment_and_no_op_results():
    async def scenario():
        client, backpack, _, equipment = item_client()
        client.objects.get(equipment).fields[int(F.ITEM_DURABILITY)] = 0
        client.objects.get(equipment).fields[int(F.ITEM_MAXDURABILITY)] = 20
        client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 15
        repairer = WorldObject(
            0x4000000000000020,
            "creature",
            {F.UNIT_NPC_FLAGS: 0x4000, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(6, 0, 0),
            name="Far Smith",
        )
        client.objects.objects[repairer.guid] = repairer
        result = await client.repair_item(equipment, vendor=repairer.guid)
        assert result["reason"] == "repairer_out_of_range"

        repairer.position = Position(2, 0, 0)
        sent = []

        def send(opcode, body):
            sent.append((opcode, body))
            client.objects.get(equipment).fields[int(F.ITEM_DURABILITY)] = 20
            client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 5

        async def drain():
            return None

        client.conn = SimpleNamespace(send=send, drain=drain)
        repaired = await client.repair_item(equipment, vendor=repairer.guid)
        assert repaired["result"] == "repaired"
        assert repaired["item"] == "0x4000000000000013"
        assert repaired["entry"] == 25 and repaired["broken"] is False
        assert repaired["durability"] == 20 and repaired["max_durability"] == 20
        assert repaired["money_spent"] == 10
        assert sent == [(packets.CMSG_REPAIR_ITEM, packets.repair_item(repairer.guid, equipment))]

        again = await client.repair_item(equipment, vendor=repairer.guid)
        assert again["result"] == "already_repaired" and len(sent) == 1
        assert (await client.repair_item(backpack, vendor=repairer.guid))["reason"] == (
            "not_repairable"
        )
        assert (await client.repair_items())["result"] == "nothing_to_repair"

        repairer.fields[int(F.UNIT_NPC_FLAGS)] = 4
        client.objects.get(equipment).fields[int(F.ITEM_DURABILITY)] = 0
        assert (await client.repair_item(equipment))["reason"] == "repairer_not_visible"

    asyncio.run(scenario())


def test_destroy_item_packet_round_trips():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.destroy_item(255, 24, 3))
        reader.feed_eof()
        destroyed = await wm.CMSG_DESTROYITEM.read(reader, 0)
        assert destroyed.bag == 255 and destroyed.slot == 24
        assert destroyed.amount == 3
        assert destroyed.unknown1 == destroyed.unknown2 == destroyed.unknown3 == 0
        assert reader.at_eof()

    asyncio.run(scenario())


def test_inventory_observations_and_positions_cover_backpack_bag_and_equipment():
    client, backpack, nested, equipment = item_client()
    assert client._item_position(backpack) == (255, 24)
    assert client._item_position(nested) == (19, 2)
    assert client._item_position(equipment) == (255, 0)
    assert client.inventory == [
        {
            "guid": "0x4000000000000010",
            "entry": 117,
            "type": "item",
            "count": 3,
            "durability": 0,
            "max_durability": 0,
            "broken": False,
        },
        {
            "guid": "0x4000000000000011",
            "entry": 4500,
            "type": "container",
            "count": 1,
            "durability": 0,
            "max_durability": 0,
            "broken": False,
        },
        {
            "guid": "0x4000000000000012",
            "entry": 159,
            "type": "item",
            "count": 5,
            "durability": 0,
            "max_durability": 0,
            "broken": False,
        },
        {
            "guid": "0x4000000000000013",
            "entry": 25,
            "type": "item",
            "count": 1,
            "durability": 7,
            "max_durability": 20,
            "broken": False,
        },
    ]

    snapshot = client.inventory
    snapshot[0]["count"] = 99
    assert client.inventory[0]["count"] == 3

    view = client.inventory_view
    assert view["equipment"][0] == {"entry": 25, "count": 1}
    assert view["equipment"][1:] == [None] * 18
    assert view["bags"][0]["name"] == "Backpack"
    assert view["bags"][0]["bag_entry"] == 0
    assert view["bags"][0]["slots"] == [None, {"entry": 117, "count": 3}] + [None] * 14
    assert view["bags"][1] == {
        "name": "Equipped bag 1",
        "bag_entry": 4500,
        "slots": [None, None, {"entry": 159, "count": 5}, None],
    }
    assert set(view["items"]) == {"25", "117", "159", "4500"}
    assert view["items"]["117"] == {
        "name": "",
        "quality": "",
        "category": "",
        "subtype": "",
        "display_id": 0,
        "item_level": 0,
        "required_level": 0,
    }


def test_item_queries_add_names_quality_and_display_ids_to_the_inventory_view():
    client, backpack, _, _ = item_client()
    sent = []
    client.conn = SimpleNamespace(send=lambda opcode, body: sent.append((opcode, body)))
    jerky = client.objects.get(backpack)

    client._identify_item(jerky)
    client._identify_item(jerky)
    assert sent == [(packets.CMSG_ITEM_QUERY_SINGLE, packets.item_query(117, backpack))]
    assert ("item", 117) in client._pending_queries

    client._on_SMSG_ITEM_QUERY_SINGLE_RESPONSE(
        SimpleNamespace(
            item=117,
            name1="Tough Jerky",
            quality=wm.ItemQuality.NORMAL,
            sell_price=25,
            inventory_type=5,
            class_and_sub_class=wm.ItemClassAndSubClass.CHEESE_OR_BREAD_OBSOLETE,
            display_id=9002,
            item_level=5,
            required_level=1,
            container_slots=0,
            item_spells=((433, 0, -1, -1, 0, -1),),
        )
    )

    assert jerky.name == "Tough Jerky"
    assert client._item_info[117]["sell_price"] == 25
    assert client._item_metadata(117)["sell_price"] == 25
    assert client._item_metadata(117)["inventory_type"] == 5
    assert client._item_metadata(117)["item_spells"] == ((433, 0, -1, -1, 0, -1),)
    assert ("item", 117) not in client._pending_queries
    assert client.inventory_view["items"]["117"] == {
        "name": "Tough Jerky",
        "quality": "normal",
        "category": "Consumable",
        "subtype": "Cheese Or Bread",
        "display_id": 9002,
        "item_level": 5,
        "required_level": 1,
    }

    another = WorldObject(0x4000000000000099, "item", {F.OBJECT_ENTRY: 117})
    client.objects.objects[another.guid] = another
    client._identify_item(another)
    assert another.name == "Tough Jerky"
    assert len(sent) == 1

    another_entry = WorldObject(0x400000000000009A, "item", {F.OBJECT_ENTRY: 159})
    client.objects.objects[another_entry.guid] = another_entry
    client._on_SMSG_ITEM_QUERY_SINGLE_RESPONSE(
        ItemQueryResponse(
            item=159,
            class_and_sub_class=(1 << 32) | 1,
            name1="Linen Bag",
            display_id=9003,
            quality=1,
            item_level=5,
            required_level=0,
            container_slots=6,
        )
    )
    assert client.inventory_view["items"]["159"]["category"] == "Bag"
    assert client.inventory_view["items"]["159"]["quality"] == "normal"


def test_item_query_response_reads_inventory_type():
    fields = [0] * 20
    fields[0] = 9002
    fields[1] = 1
    fields[4] = 25
    fields[5] = 5
    fields[8] = 5
    fields[9] = 1
    body = (
        struct.pack("<I", 117)
        + struct.pack("<Q", 0)
        + b"Tough Jerky\0\0\0\0"
        + struct.pack("<20I", *fields)
        + bytes(304)
        + b"\0"
        + bytes(56)
    )

    response = ItemQueryResponse.unpack(body)

    assert response.inventory_type == 5
    assert response.item_level == 5


def test_use_item_resolves_the_observed_guid_and_waits_for_the_spell_launch():
    async def scenario():
        client, _, nested, _ = item_client()
        requested = {}

        async def request(opcode, body, predicate, timeout):
            requested.update(opcode=opcode, body=body)
            packet = SimpleNamespace(
                name="SMSG_SPELL_GO", message=SimpleNamespace(caster=1, spell=430)
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.use_item(nested)
        assert result == {
            "result": "launched",
            "spell": 430,
            "item": "0x4000000000000012",
        }
        assert requested == {
            "opcode": 0x0AB,
            "body": packets.use_item(19, 2, 0, None),
        }
        event = client.journal.query(["item_use_result"])[-1]
        assert event["item"] == "0x4000000000000012"
        assert event["spell"] == 430 and event["result"] == "launched"

    asyncio.run(scenario())


def test_use_item_targets_a_gameobject_with_the_item_spell_flag():
    async def scenario():
        client, _, nested, equipment = item_client()
        grave = WorldObject(
            0xF130000002B7AA,
            "gameobject",
            position=Position(2, 0, 0),
            name="Marla's Grave",
        )
        client.objects.objects[grave.guid] = grave
        requested = {}

        async def request(opcode, body, predicate, timeout):
            requested.update(opcode=opcode, body=body)
            packet = SimpleNamespace(
                name="SMSG_SPELL_GO", message=SimpleNamespace(caster=1, spell=20364)
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.use_item(
            nested,
            target=grave.guid,
            target_flags=packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED,
        )
        assert result == {
            "result": "launched",
            "spell": 20364,
            "item": "0x4000000000000012",
            "target": "0x00F130000002B7AA",
        }
        assert requested == {
            "opcode": 0x0AB,
            "body": packets.use_item(
                19,
                2,
                0,
                grave.guid,
                target_flags=packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED,
            ),
        }

        equipment_target = await client.use_item(
            nested,
            target=equipment,
            target_flags=packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED,
        )
        assert equipment_target["reason"] == "not_visible"
        missing_flags = await client.use_item(nested, target=grave.guid)
        assert missing_flags["reason"] == "not_visible"
        flags_without_target = await client.use_item(
            nested,
            target_flags=packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED,
        )
        assert flags_without_target["reason"] == "target_required"
        locked_without_gameobject = await client.use_item(
            nested,
            target=grave.guid,
            target_flags=packets.TARGET_FLAG_LOCKED,
        )
        assert locked_without_gameobject["reason"] == "invalid_target_flags"

    asyncio.run(scenario())


def test_use_item_preserves_server_reasons_and_rejects_unseen_targets_locally():
    async def scenario():
        client, backpack, _, _ = item_client()
        result = await client.use_item(backpack, target=999)
        assert result["reason"] == "not_visible"
        assert client.journal.query(["action_failed"])[-1]["action"] == "use_item"

        async def inventory_failure(*args):
            return SimpleNamespace(
                name="SMSG_INVENTORY_CHANGE_FAILURE",
                message=SimpleNamespace(result=wm.InventoryResult.ITEM_NOT_FOUND),
            )

        client._request = inventory_failure
        result = await client.use_item(backpack)
        assert result == {
            "result": "failed",
            "reason": "item_not_found",
            "item": "0x4000000000000010",
        }

        async def spell_failure(*args):
            return SimpleNamespace(
                name="SMSG_CAST_RESULT",
                message=SimpleNamespace(
                    result=wm.SimpleSpellCastResult.FAILURE,
                    reason=wm.CastFailureReason.BAD_TARGETS,
                ),
            )

        client._request = spell_failure
        result = await client.use_item(backpack)
        assert result["reason"] == "bad_targets"

    asyncio.run(scenario())


def test_inventory_updates_are_journaled_without_exposing_slot_controls():
    async def scenario():
        client, backpack, _, _ = item_client()
        item = client.objects.get(backpack)
        item.fields[int(F.ITEM_STACK_COUNT)] = 2
        client._observe_item_update(item, {int(F.ITEM_STACK_COUNT): 2})
        event = client.journal.query(["item_changed"])[-1]
        assert event["guid"] == "0x4000000000000010" and event["count"] == 2
        assert event["durability"] == 0 and event["max_durability"] == 0
        assert event["broken"] is False

        equipment = client.objects.get(0x4000000000000013)
        equipment.fields[int(F.ITEM_DURABILITY)] = 0
        client._observe_item_update(equipment, {int(F.ITEM_DURABILITY): 0})
        broken = client.journal.query(["item_changed"])[-1]
        assert broken["durability"] == 0 and broken["max_durability"] == 20
        assert broken["broken"] is True

        result = await client.use_item(999)
        assert result["reason"] == "item_not_in_inventory"

    asyncio.run(scenario())


def test_destroy_item_resolves_bag_positions_and_waits_for_server_update():
    async def scenario():
        client, backpack, nested, equipment = item_client()
        sent = []

        def send(opcode, body):
            sent.append((opcode, body))
            client.objects.remove(backpack)

        async def drain():
            return None

        client.conn = SimpleNamespace(send=send, drain=drain)
        result = await client.destroy_item(backpack)
        assert result == {
            "result": "destroyed",
            "item": "0x4000000000000010",
            "entry": 117,
            "count": 3,
        }
        assert sent == [(packets.CMSG_DESTROYITEM, packets.destroy_item(255, 24, 3))]
        event = client.journal.query(["item_destroyed"])[-1]
        assert event["item"] == "0x4000000000000010" and event["count"] == 3

        sent.clear()

        def send_partial(opcode, body):
            sent.append((opcode, body))
            client.objects.get(nested).fields[int(F.ITEM_STACK_COUNT)] = 3

        client.conn = SimpleNamespace(send=send_partial, drain=drain)
        result = await client.destroy_item(nested, count=2)
        assert result["result"] == "destroyed" and result["count"] == 2
        assert sent == [(packets.CMSG_DESTROYITEM, packets.destroy_item(19, 2, 2))]

        equipment_result = await client.destroy_item(equipment)
        assert equipment_result["reason"] == "item_not_in_bag"
        invalid_count = await client.destroy_item(nested, count=4)
        assert invalid_count["reason"] == "invalid_count"

    asyncio.run(scenario())


def test_sell_item_packet_round_trips():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.sell_item(10, 20, 3))
        reader.feed_eof()
        sell = await wm.CMSG_SELL_ITEM.read(reader, 0)
        assert sell.vendor == 10 and sell.item == 20 and sell.amount == 3
        assert reader.at_eof()

    asyncio.run(scenario())


def test_sell_item_discovers_vendor_and_verifies_inventory_and_money():
    async def scenario():
        client, backpack, nested, _ = item_client()
        vendor = WorldObject(
            0x4000000000000020,
            "creature",
            {F.UNIT_NPC_FLAGS: 4, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(2, 0, 0),
            name="Vendor",
        )
        client.objects.objects[vendor.guid] = vendor
        sent = []

        def send(opcode, body):
            sent.append((opcode, body))
            if body == packets.sell_item(vendor.guid, backpack, 3):
                client.objects.remove(backpack)
                client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 25
            elif body == packets.sell_item(vendor.guid, nested, 2):
                client.objects.get(nested).fields[int(F.ITEM_STACK_COUNT)] = 3
                client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 35

        async def drain():
            return None

        client.conn = SimpleNamespace(send=send, drain=drain)
        visible = [unit for unit in client.nearby(40) if unit.get("is_vendor")]
        assert [unit["name"] for unit in visible] == ["Vendor"]

        sold = await client.sell_item(backpack, vendor=vendor.guid)
        assert sold == {
            "result": "sold",
            "vendor": "0x4000000000000020",
            "item": "0x4000000000000010",
            "entry": 117,
            "count": 3,
            "money_received": 25,
        }
        assert sent == [
            (
                packets.CMSG_SELL_ITEM,
                packets.sell_item(vendor.guid, backpack, 3),
            )
        ]
        event = client.journal.query(["item_sold"])[-1]
        assert event["item"] == "0x4000000000000010"
        assert event["money_received"] == 25

        partial = await client.sell_item(nested, count=2)
        assert partial["result"] == "sold" and partial["count"] == 2
        assert partial["money_received"] == 10
        assert sent[-1] == (
            packets.CMSG_SELL_ITEM,
            packets.sell_item(vendor.guid, nested, 2),
        )

    asyncio.run(scenario())


def test_sell_item_surfaces_server_rejection_and_vendor_range_errors():
    async def scenario():
        client, backpack, _, _ = item_client()
        vendor = WorldObject(
            0x4000000000000020,
            "creature",
            {F.UNIT_NPC_FLAGS: 4, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(6, 0, 0),
            name="Far Vendor",
        )
        client.objects.objects[vendor.guid] = vendor
        result = await client.sell_item(backpack, vendor=vendor.guid)
        assert result["reason"] == "vendor_out_of_range"

        vendor.position = Position(2, 0, 0)
        sent = []

        def reject(opcode, body):
            sent.append((opcode, body))
            client._on_SMSG_SELL_ITEM(SellItemResponse(guid=vendor.guid, item=backpack, result=2))

        async def drain():
            return None

        client.conn = SimpleNamespace(send=reject, drain=drain)
        result = await client.sell_item(backpack, vendor=vendor.guid)
        assert result["reason"] == "cant_sell_item"
        assert result["server_result"] == 2
        assert sent == [
            (
                packets.CMSG_SELL_ITEM,
                packets.sell_item(vendor.guid, backpack, 3),
            )
        ]

        empty_client, empty_item, _, _ = item_client()
        missing = await empty_client.sell_item(empty_item)
        assert missing["reason"] == "vendor_not_visible"

    asyncio.run(scenario())


def test_sell_item_rejects_equipment_bad_counts_and_non_vendor_targets():
    async def scenario():
        client, backpack, _, equipment = item_client()
        vendor = WorldObject(
            0x4000000000000020,
            "creature",
            {F.UNIT_NPC_FLAGS: 4, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(2, 0, 0),
            name="Nearest Vendor",
        )
        farther = WorldObject(
            0x4000000000000021,
            "creature",
            {F.UNIT_NPC_FLAGS: 4, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(8, 0, 0),
            name="Farther Vendor",
        )
        non_vendor = WorldObject(
            0x4000000000000022,
            "creature",
            {F.UNIT_NPC_FLAGS: 0, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(1, 0, 0),
            name="Guard",
        )
        for obj in (farther, vendor, non_vendor):
            client.objects.objects[obj.guid] = obj

        assert (await client.sell_item(equipment))["reason"] == "item_not_in_bag"
        assert (await client.sell_item(backpack, count=0))["reason"] == "invalid_count"
        assert (await client.sell_item(backpack, count=4))["reason"] == "invalid_count"
        assert (await client.sell_item(backpack, vendor=non_vendor.guid))[
            "reason"
        ] == "vendor_not_visible"

        sent = []

        def send(opcode, body):
            sent.append((opcode, body))
            client.objects.remove(backpack)
            client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 15

        async def drain():
            return None

        client.conn = SimpleNamespace(send=send, drain=drain)
        sold = await client.sell_item(backpack)
        assert sold["result"] == "sold" and sold["vendor"] == "0x4000000000000020"
        assert sent == [
            (
                packets.CMSG_SELL_ITEM,
                packets.sell_item(vendor.guid, backpack, 3),
            )
        ]

    asyncio.run(scenario())


def test_sell_item_allows_an_empty_bag_container_in_the_backpack():
    async def scenario():
        client, _, _, _ = item_client()
        pouch_guid = 0x4000000000000014
        set_guid(client.objects.get(1).fields, 486 + 25 * 2, pouch_guid)
        pouch = WorldObject(pouch_guid, "container", {F.OBJECT_ENTRY: 828})
        client.objects.objects[pouch_guid] = pouch
        vendor = WorldObject(
            0x4000000000000020,
            "creature",
            {F.UNIT_NPC_FLAGS: 4, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
            position=Position(2, 0, 0),
            name="Vendor",
        )
        client.objects.objects[vendor.guid] = vendor
        sent = []

        def send(opcode, body):
            sent.append((opcode, body))
            client.objects.remove(pouch_guid)
            client.objects.get(1).fields[int(F.PLAYER_FIELD_COINAGE)] = 5

        async def drain():
            return None

        client.conn = SimpleNamespace(send=send, drain=drain)
        sold = await client.sell_item(pouch_guid)
        assert sold["result"] == "sold" and sold["entry"] == 828
        assert sent == [(packets.CMSG_SELL_ITEM, packets.sell_item(vendor.guid, pouch_guid, 1))]

    asyncio.run(scenario())
