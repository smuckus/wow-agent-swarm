import asyncio
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.items import (
    CONTAINER_FIRST_SLOT,
    EQUIPMENT_SLOT_COUNT,
    MAIN_BAG,
    PLAYER_INVENTORY_FIELD,
)
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.config import ServerSettings

PANTS = 0x4000000000000011
SHIELD = 0x4000000000000015
JERKY = 0x4000000000000013


def set_guid(fields, field, guid):
    fields[field] = guid & 0xFFFFFFFF
    fields[field + 1] = guid >> 32


def equipment_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    me = WorldObject(1, "player")
    client.objects.objects[1] = me
    equipped = (
        (0x4000000000000010, 3, 38),
        (PANTS, 6, 39),
        (0x4000000000000012, 7, 40),
        (0x4000000000000014, 15, 25),
        (SHIELD, 16, 2362),
    )
    for guid, slot, entry in equipped:
        set_guid(me.fields, PLAYER_INVENTORY_FIELD + slot * 2, guid)
        fields = {F.OBJECT_ENTRY: entry, F.ITEM_STACK_COUNT: 1}
        if entry == 39:
            fields.update({F.ITEM_DURABILITY: 25, F.ITEM_MAXDURABILITY: 25})
        client.objects.objects[guid] = WorldObject(guid, "item", fields)
    for slot, guid, entry in ((23, JERKY, 117), (24, 0x4000000000000016, 6948)):
        set_guid(me.fields, PLAYER_INVENTORY_FIELD + slot * 2, guid)
        client.objects.objects[guid] = WorldObject(
            guid, "item", {F.OBJECT_ENTRY: entry, F.ITEM_STACK_COUNT: 3 if entry == 117 else 1}
        )
    client._item_info.update(
        {
            39: {
                "name": "Recruit's Pants",
                "quality": "poor",
                "category": "Armor",
                "subtype": "Leather",
                "display_id": 100,
                "item_level": 1,
                "required_level": 1,
            },
            2362: {"name": "Worn Wooden Shield", "quality": "poor"},
        }
    )
    client.conn = object()
    return client


def move_player_slot(client, source, destination):
    me = client.objects.get(1)
    guid = client._item_field_guid(me, PLAYER_INVENTORY_FIELD + source * 2)
    set_guid(me.fields, PLAYER_INVENTORY_FIELD + destination * 2, guid)
    set_guid(me.fields, PLAYER_INVENTORY_FIELD + source * 2, 0)


def test_equipment_packets_round_trip_with_protocol_readers():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.auto_equip_item(255, 25))
        reader.feed_eof()
        equip = await wm.CMSG_AUTOEQUIP_ITEM.read(reader, 0)
        assert (equip.source_bag, equip.source_slot) == (255, 25) and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.swap_item(255, 6, 19, 2))
        reader.feed_eof()
        swap = await wm.CMSG_SWAP_ITEM.read(reader, 0)
        assert (swap.destination_bag, swap.destionation_slot) == (255, 6)
        assert (swap.source_bag, swap.source_slot) == (19, 2) and reader.at_eof()

    asyncio.run(scenario())


def test_equipment_observes_owned_slots_and_metadata_without_leaking_mutation():
    client = equipment_client()
    equipment = client.equipment

    assert len(equipment) == EQUIPMENT_SLOT_COUNT and equipment[0] is None
    assert equipment[6] == {
        "slot": 6,
        "slot_name": "legs",
        "guid": "0x4000000000000011",
        "entry": 39,
        "count": 1,
        "durability": 25,
        "max_durability": 25,
        "broken": False,
        "name": "Recruit's Pants",
        "quality": "poor",
        "category": "Armor",
        "subtype": "Leather",
        "display_id": 100,
        "item_level": 1,
        "required_level": 1,
    }
    assert equipment[16]["slot_name"] == "off_hand"
    assert equipment[16]["name"] == "Worn Wooden Shield"
    equipment[6]["entry"] = 999
    assert client.equipment[6]["entry"] == 39


def test_equip_carried_bag_adds_storage_without_replacing_equipment():
    async def scenario():
        client = equipment_client()
        bag = 0x4000000000000020
        client.objects.objects[bag] = WorldObject(
            bag,
            "container",
            {F.OBJECT_ENTRY: 805, F.CONTAINER_NUM_SLOTS: 6},
        )
        client._item_info[805] = {
            "name": "Small Red Pouch",
            "category": "Bag",
            "container_slots": 6,
        }
        set_guid(client.me.fields, PLAYER_INVENTORY_FIELD + 25 * 2, bag)
        before = client.storage_capacity(client.carried_inventory)

        async def request(opcode, body, predicate, timeout):
            assert opcode == packets.CMSG_SWAP_ITEM
            assert body == packets.swap_item(MAIN_BAG, 19, MAIN_BAG, 25)
            move_player_slot(client, 25, 19)
            packet = SimpleNamespace(name="SMSG_UPDATE_OBJECT", message=None)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.equip_item(bag)
        after = client.storage_capacity(client.carried_inventory)
        assert result["result"] == "equipped" and result["slot_name"] == "bag 1"
        assert after["free_slots"] == before["free_slots"] + 7
        assert not after["bags_to_equip"]
        assert client.equipment[6]["entry"] == 39

    asyncio.run(scenario())


def test_unequip_and_auto_equip_move_the_observed_item_and_wait_for_server_state():
    async def scenario():
        client = equipment_client()
        sent = []
        steps = [
            lambda: move_player_slot(client, 6, 25),
            lambda: move_player_slot(client, 25, 6),
        ]

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            steps.pop(0)()
            packet = SimpleNamespace(name="SMSG_UPDATE_OBJECT", message=None)
            assert predicate(packet)
            return packet

        client._request = request
        unequipped = await client.unequip_item(PANTS)
        assert unequipped == {
            "result": "unequipped",
            "item": "0x4000000000000011",
            "entry": 39,
            "slot": 6,
            "slot_name": "legs",
        }
        assert sent[-1] == (
            packets.CMSG_SWAP_ITEM,
            packets.swap_item(MAIN_BAG, 25, MAIN_BAG, 6),
        )
        assert client.equipment[6] is None and client._item_position(PANTS) == (255, 25)

        equipped = await client.equip_item(PANTS)
        assert equipped == {
            "result": "equipped",
            "item": "0x4000000000000011",
            "entry": 39,
            "slot": 6,
            "slot_name": "legs",
        }
        assert sent[-1] == (
            packets.CMSG_AUTOEQUIP_ITEM,
            packets.auto_equip_item(MAIN_BAG, 25),
        )
        assert client._item_position(PANTS) == (255, 6)
        assert client.equipment[6]["name"] == "Recruit's Pants"
        assert [
            event["kind"] for event in client.journal.query(["item_unequipped", "item_equipped"])
        ] == ["item_unequipped", "item_equipped"]

    asyncio.run(scenario())


def test_explicit_equip_uses_a_swap_and_maps_server_slot_rejections():
    async def scenario():
        client = equipment_client()
        sent = []
        steps = [
            lambda: move_player_slot(client, 16, 25),
            "reject",
            lambda: move_player_slot(client, 25, 16),
        ]

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            step = steps.pop(0)
            if step == "reject":
                packet = SimpleNamespace(
                    name="SMSG_INVENTORY_CHANGE_FAILURE",
                    message=SimpleNamespace(result=wm.InventoryResult.ITEM_DOESNT_GO_TO_SLOT),
                )
            else:
                step()
                packet = SimpleNamespace(name="SMSG_UPDATE_OBJECT", message=None)
            assert predicate(packet)
            return packet

        client._request = request
        assert (await client.unequip_item(SHIELD))["slot_name"] == "off_hand"
        rejected = await client.equip_item(SHIELD, slot=0)
        assert rejected == {
            "result": "failed",
            "reason": "item_doesnt_go_to_slot",
            "item": "0x4000000000000015",
        }
        assert client._item_position(SHIELD) == (255, 25)

        equipped = await client.equip_item(SHIELD, slot=16)
        assert equipped == {
            "result": "equipped",
            "item": "0x4000000000000015",
            "entry": 2362,
            "slot": 16,
            "slot_name": "off_hand",
        }
        assert sent[-1] == (
            packets.CMSG_SWAP_ITEM,
            packets.swap_item(MAIN_BAG, 16, MAIN_BAG, 25),
        )

    asyncio.run(scenario())


def test_unequip_falls_back_to_an_empty_equipped_bag_slot():
    async def scenario():
        client = equipment_client()
        me = client.objects.get(1)
        for index, slot in enumerate(range(23, 39), start=1):
            set_guid(me.fields, PLAYER_INVENTORY_FIELD + slot * 2, 0x4000000000000100 + index)
        bag_guid = 0x4000000000000200
        bag = WorldObject(bag_guid, "container", {F.OBJECT_ENTRY: 4500, F.CONTAINER_NUM_SLOTS: 2})
        set_guid(bag.fields, CONTAINER_FIRST_SLOT, 0x4000000000000201)
        set_guid(me.fields, PLAYER_INVENTORY_FIELD + 19 * 2, bag_guid)
        client.objects.objects[bag_guid] = bag
        sent = []

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            set_guid(bag.fields, CONTAINER_FIRST_SLOT + 2, PANTS)
            set_guid(me.fields, PLAYER_INVENTORY_FIELD + 6 * 2, 0)
            packet = SimpleNamespace(name="SMSG_UPDATE_OBJECT", message=None)
            assert predicate(packet)
            return packet

        client._request = request
        assert (await client.unequip_item(PANTS))["result"] == "unequipped"
        assert client._item_position(PANTS) == (19, 1)
        assert sent == [
            (
                packets.CMSG_SWAP_ITEM,
                packets.swap_item(19, 1, MAIN_BAG, 6),
            )
        ]

    asyncio.run(scenario())


def test_equipment_actions_reject_invalid_items_slots_connection_and_full_bags():
    async def scenario():
        client = equipment_client()
        requests = []

        async def request(*args):
            requests.append(args)
            raise AssertionError("no request should be sent")

        client._request = request
        assert (await client.equip_item(0x4000000000000014))["reason"] == "item_not_in_bag"
        assert (await client.unequip_item(JERKY))["reason"] == "item_not_equipped"
        move_player_slot(client, 6, 25)
        assert (await client.equip_item(PANTS, slot=19))["reason"] == "invalid_slot"
        assert (await client.equip_item(PANTS, slot=True))["reason"] == "invalid_slot"

        me = client.objects.get(1)
        client.conn = None
        assert (await client.equip_item(PANTS))["reason"] == "not_connected"
        move_player_slot(client, 25, 6)
        assert (await client.unequip_item(PANTS))["reason"] == "not_connected"

        client.conn = object()
        for index, slot in enumerate(range(23, 39), start=1):
            set_guid(me.fields, PLAYER_INVENTORY_FIELD + slot * 2, 0x4000000000000300 + index)
        assert (await client.unequip_item(PANTS))["reason"] == "no_empty_slot"
        assert requests == []

    asyncio.run(scenario())
