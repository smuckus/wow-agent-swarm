import asyncio
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.items import ItemQueryResponse
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.config import ServerSettings
from wowswarm.policy import GameAPI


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
    client.objects.objects[equipment] = WorldObject(equipment, "item", {F.OBJECT_ENTRY: 25})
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

    asyncio.run(scenario())


def test_inventory_observations_and_positions_cover_backpack_bag_and_equipment():
    client, backpack, nested, equipment = item_client()
    assert client._item_position(backpack) == (255, 24)
    assert client._item_position(nested) == (19, 2)
    assert client._item_position(equipment) == (255, 0)
    assert client.inventory == [
        {"guid": "0x4000000000000010", "entry": 117, "type": "item", "count": 3},
        {"guid": "0x4000000000000011", "entry": 4500, "type": "container", "count": 1},
        {"guid": "0x4000000000000012", "entry": 159, "type": "item", "count": 5},
        {"guid": "0x4000000000000013", "entry": 25, "type": "item", "count": 1},
    ]

    g = GameAPI(client)
    snapshot = g.inventory
    snapshot[0]["count"] = 99
    assert g.inventory[0]["count"] == 3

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
            class_and_sub_class=wm.ItemClassAndSubClass.CHEESE_OR_BREAD_OBSOLETE,
            display_id=9002,
            item_level=5,
            required_level=1,
            container_slots=0,
        )
    )

    assert jerky.name == "Tough Jerky"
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

        g = GameAPI(client)
        assert not hasattr(g, "_item_position")
        result = await g.dispatch("use_item", [999])
        assert result["reason"] == "item_not_in_inventory"

    asyncio.run(scenario())
