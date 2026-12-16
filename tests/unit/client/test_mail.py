import asyncio
import struct
from types import SimpleNamespace

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import GAMEOBJECT_TYPE_ID, Position, WorldObject
from wowswarm.client.world import Packet, parse_body
from wowswarm.config import ServerSettings


def mail_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(
        2, "gameobject", {GAMEOBJECT_TYPE_ID: 19}, position=Position(1, 0, 0)
    )
    client.mailbox_guid = 2
    return client


def test_send_mail_counts_utf8_bytes_and_keeps_the_5875_reserved_tail():
    async def scenario():
        body = packets.send_mail(123, "Someone", "Héllo", "A letter", 50, 456, 70)
        reader = asyncio.StreamReader()
        reader.feed_data(body)
        reader.feed_eof()
        m = await wm.CMSG_SEND_MAIL.read(reader, len(body))
        assert (m.mailbox, m.receiver, m.subject, m.body) == (123, "Someone", "Héllo", "A letter")
        assert (m.item, m.money, m.cash_on_delivery_amount) == (456, 50, 70)
        # The generated reader accounts for the u64 but misses the reserved u8.
        assert await reader.read() == b"\0"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "action,result,extra",
    [
        (0, 0, b""),
        (0, 3, b""),
        (2, 0, struct.pack("<II", 117, 2)),
        (2, 1, struct.pack("<I", 50)),
        (2, 3, struct.pack("<II", 0, 0)),
    ],
)
def test_mail_results_preserve_all_branches(action, result, extra):
    p = asyncio.run(parse_body(0x239, struct.pack("<III", 7, action, result) + extra))
    assert p.error is None
    assert p.message.mail_id == 7 and p.message.result.value == result
    if action == 2 and result == 0:
        assert p.message.item == 117 and p.message.item_count == 2
    elif result == 1:
        assert p.message.equip_error == 50


def test_mail_is_restricted_to_a_visible_mailbox_and_observed_letter_ids():
    async def scenario():
        client = mail_client()
        assert (await client.read_mail(123))["reason"] == "no_such_mail"
        assert (await client.delete_mail(123))["reason"] == "no_such_mail"
        assert (await client.mailbox(999))["reason"] == "not_visible"
        client.objects.get(2).position = Position(100, 0, 0)
        assert (await client.mailbox(2))["reason"] == "out_of_range"
        client.objects.get(2).position = Position(1, 0, 0)
        client.objects.get(2).fields[GAMEOBJECT_TYPE_ID] = 5
        assert (await client.mailbox(2))["reason"] == "not_a_mailbox"

    asyncio.run(scenario())


def test_mail_body_queries_take_the_text_id_only_from_an_owned_observation():
    async def scenario():
        client = mail_client()
        client.mails[5] = {"id": 5, "item_text_id": 77, "mail_template_id": 0, "subject": "Hello"}
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        client.conn = Connection()

        async def reply(action, opcode, body, predicate):
            assert opcode == packets.CMSG_ITEM_TEXT_QUERY
            assert struct.unpack("<IQ", body) == (77, 0)
            response = Packet(0x244, b"", SimpleNamespace(item_text_id=77, text="Private text"))
            assert predicate(response)
            return response

        client._game_request = reply
        result = await client.read_mail(5)
        assert result["body"] == "Private text" and result["result"] == "read"
        assert sent == [(packets.CMSG_MAIL_MARK_AS_READ, packets.quest_at(2, 5))]
        assert client.journal.query(["mail_read"])[-1]["body"] == "Private text"
        assert (await client.read_mail(77))["reason"] == "no_such_mail"

    asyncio.run(scenario())


def test_subject_and_body_limits_are_in_bytes_not_characters():
    async def scenario():
        client = mail_client()
        assert (await client.send_mail(2, "Someone", "é" * 33, "body"))[
            "reason"
        ] == "subject_too_long"
        assert (await client.send_mail(2, "Someone", "subject", "é" * 251))[
            "reason"
        ] == "body_too_long"
        assert (await client.send_mail(2, "Someone", "subject", "body", money=-1))[
            "reason"
        ] == "invalid_money"

    asyncio.run(scenario())
