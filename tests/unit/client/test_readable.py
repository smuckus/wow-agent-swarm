import asyncio
import struct
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.world import parse_body
from wowswarm.config import ServerSettings
from wowswarm.player import PlayerAPI

OBJECT = 0xF110000000000042
ENTRY = 175749


def query_response(*, info_type=9, name="Icecrown and the Frozen Throne", raw_data=None):
    return wm.SMSG_GAMEOBJECT_QUERY_RESPONSE(
        entry_id=ENTRY,
        info_type=info_type,
        display_id=100,
        name1=name,
        name2="",
        name3="",
        name4="",
        name5="",
        raw_data=[2012, 0, 0, 0, 0, 0] if raw_data is None else raw_data,
    )


def readable_client() -> tuple[HeadlessClient, WorldObject]:
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.conn = object()
    obj = WorldObject(
        OBJECT,
        "gameobject",
        {F.OBJECT_ENTRY: ENTRY},
        position=Position(2, 0, 0),
    )
    client.objects.objects[OBJECT] = obj
    client._on_SMSG_GAMEOBJECT_QUERY_RESPONSE(query_response())
    return client, obj


def test_gameobject_query_records_readable_template_page_metadata():
    client, obj = readable_client()

    assert obj.name == "Icecrown and the Frozen Throne"
    assert client._gameobject_info[ENTRY] == {
        "type": 9,
        "display_id": 100,
        "raw_data": [2012, 0, 0, 0, 0, 0],
    }
    assert client._known_page_ids == {2012}


def test_read_object_opens_then_queries_the_observed_page_chain():
    async def scenario():
        client, obj = readable_client()
        calls = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            calls.append((opcode, body))
            assert opcode == packets.CMSG_PAGE_TEXT_QUERY
            first = wm.SMSG_PAGE_TEXT_QUERY_RESPONSE(
                page_id=2012,
                text="The first page.",
                next_page_id=2013,
            )
            second = wm.SMSG_PAGE_TEXT_QUERY_RESPONSE(
                page_id=2013,
                text="The final page.",
                next_page_id=0,
            )
            client._on_SMSG_PAGE_TEXT_QUERY_RESPONSE(first)
            client._on_SMSG_PAGE_TEXT_QUERY_RESPONSE(second)
            packet = SimpleNamespace(name="SMSG_PAGE_TEXT_QUERY_RESPONSE", message=first)
            assert predicate(packet)
            return packet

        client._request = request
        player = PlayerAPI(client)
        result = await player.read_object(OBJECT)

        assert result == {
            "result": "read",
            "object": f"0x{OBJECT:016X}",
            "name": "Icecrown and the Frozen Throne",
            "page_id": 2012,
            "text": "The first page.",
            "next_page_id": 2013,
        }
        assert calls == [(packets.CMSG_PAGE_TEXT_QUERY, packets.page_text_query(2012, OBJECT))]
        assert client.page_texts == {
            2012: {"page_id": 2012, "text": "The first page.", "next_page_id": 2013},
            2013: {"page_id": 2013, "text": "The final page.", "next_page_id": 0},
        }
        assert client.readable == {
            "guid": f"0x{OBJECT:016X}",
            "name": obj.name,
            "page_id": 2013,
            "text": "The final page.",
            "next_page_id": 0,
        }
        assert player.snapshot()["readable"] == client.readable
        assert player.snapshot()["page_texts"] == client.page_texts

        pages = client.journal.query(["page_text"])
        assert [(page["page_id"], page["text"]) for page in pages] == [
            (2012, "The first page."),
            (2013, "The final page."),
        ]
        assert all(page["guid"] == f"0x{OBJECT:016X}" for page in pages)
        assert client.journal.query(["readable_opened"])[-1]["guid"] == f"0x{OBJECT:016X}"

        # The server already sent the whole chain, so reading the next page is
        # local and does not issue another database query.
        cached = await player.read_page(2013)
        assert cached["page_id"] == 2013
        assert cached["text"] == "The final page."
        assert len(calls) == 1

    asyncio.run(scenario())


def test_paged_goober_uses_the_object_before_querying_its_observed_page():
    async def scenario():
        client, _ = readable_client()
        data = [0] * 24
        data[7] = 358
        client._on_SMSG_GAMEOBJECT_QUERY_RESPONSE(
            query_response(
                info_type=10,
                name="The Lay of Ameth'Aran",
                raw_data=data,
            )
        )
        calls = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            calls.append((opcode, body))
            if opcode == packets.CMSG_GAMEOBJ_USE:
                message = wm.SMSG_GAMEOBJECT_PAGETEXT(guid=OBJECT)
                client._on_SMSG_GAMEOBJECT_PAGETEXT(message)
                packet = SimpleNamespace(name="SMSG_GAMEOBJECT_PAGETEXT", message=message)
            else:
                message = wm.SMSG_PAGE_TEXT_QUERY_RESPONSE(
                    page_id=358,
                    text="The page.",
                    next_page_id=0,
                )
                client._on_SMSG_PAGE_TEXT_QUERY_RESPONSE(message)
                packet = SimpleNamespace(name="SMSG_PAGE_TEXT_QUERY_RESPONSE", message=message)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.read_object(OBJECT)
        assert result["result"] == "read" and result["text"] == "The page."
        assert calls == [
            (packets.CMSG_GAMEOBJ_USE, packets.guid_body(OBJECT)),
            (packets.CMSG_PAGE_TEXT_QUERY, packets.page_text_query(358, OBJECT)),
        ]

    asyncio.run(scenario())


def test_readable_actions_reject_unknown_objects_and_pages():
    async def scenario():
        client, _ = readable_client()
        requests = []

        async def request(*args):
            requests.append(args)
            raise AssertionError("no request should be sent")

        client._request = request
        missing = await client.read_object(999)
        assert missing == {
            "result": "failed",
            "reason": "object_not_visible",
            "object": "0x00000000000003E7",
        }
        unknown = await client.read_page(9999)
        assert unknown == {
            "result": "failed",
            "reason": "unknown_page",
            "page_id": 9999,
        }
        assert (await client.read_page(0))["reason"] == "invalid_page_id"

        client._on_SMSG_GAMEOBJECT_QUERY_RESPONSE(
            query_response(info_type=3, name="Chest", raw_data=[57, 0, 0, 0, 0, 0])
        )
        chest = await client.read_object(OBJECT)
        assert chest == {
            "result": "failed",
            "reason": "not_readable",
            "object": f"0x{OBJECT:016X}",
        }
        assert requests == []
        assert client.journal.query(["action_failed"])[-1]["action"] == "read_object"

    asyncio.run(scenario())


def test_page_text_query_body_matches_the_vanilla_layout():
    assert packets.page_text_query(2012, OBJECT) == (
        b"\xdc\x07\x00\x00\x42\x00\x00\x00\x00\x00\x10\xf1"
    )


def test_gameobject_query_response_reader_keeps_the_full_template_data_union():
    body = struct.pack("<III", ENTRY, 10, 100)
    body += b"The Lay of Ameth'Aran\0\0\0\0Icon\0"
    data = [0] * 24
    data[7] = 358
    body += struct.pack("<24I", *data)

    packet = asyncio.run(parse_body(0x05F, body))
    assert packet.error is None
    assert packet.message.name1 == "The Lay of Ameth'Aran"
    assert packet.message.raw_data == data

    missing = asyncio.run(parse_body(0x05F, struct.pack("<I", ENTRY | 0x80000000)))
    assert missing.error is None
    assert missing.message.entry_id == ENTRY | 0x80000000
    assert missing.message.raw_data is None
