"""Mail is exchanged through real game clients; assertions use the saved mail rows."""

import asyncio
import secrets

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


@pytest.fixture
def at_mailbox(query, eventually):
    # Goldshire's mailbox: setup knows the world DB; client code sees only game objects.
    spawn = query(
        "mangos",
        "SELECT g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE t.type = 19 AND g.map = 0 ORDER BY "
        "POW(g.position_x + 8949, 2) + POW(g.position_y + 132, 2) LIMIT 1",
    )[0]

    def setup(money=0):
        def prepare(name):
            eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
            query(
                "characters",
                "UPDATE characters SET money = %s, position_x = %s, "
                "position_y = %s, position_z = %s WHERE name = %s",
                money,
                spawn["x"] + 1.5,
                spawn["y"],
                spawn["z"],
                name,
            )

        return prepare

    return setup


async def visible_mailbox(client):
    assert await client.wait_until(
        lambda: any(o.gameobject_type == 19 for o in client.objects.objects.values())
    )
    return next(o.guid for o in client.objects.objects.values() if o.gameobject_type == 19)


async def observed_mailbox(player: PlayerAPI) -> int:
    async with asyncio.timeout(10):
        while True:
            for unit in player.snapshot()["nearby"]:
                if unit.get("gameobject_type") == 19:
                    return int(unit["guid"], 16)
            await asyncio.sleep(0.05)


async def exchange_text_mail(
    sender: PlayerAPI, recipient: PlayerAPI, recipient_name: str, subject: str, body: str
) -> int:
    box = await observed_mailbox(sender)
    recipient_box = await observed_mailbox(recipient)
    sent = await sender.send_mail(box, recipient_name, subject, body)
    assert sent["result"] == "sent", sent
    async with asyncio.timeout(10):
        while not recipient.events(("mail_arrived",)):
            await asyncio.sleep(0.05)
    inbox = await recipient.mailbox(recipient_box)
    assert inbox["result"] == "opened", inbox
    sender_name = sender.snapshot()["character"]["name"]
    letter = next(m for m in inbox["mails"] if m["subject"] == subject)
    assert letter["sender_name"] == sender_name
    mail_id = letter["id"]
    read = await recipient.read_mail(mail_id)
    assert read["result"] == "read" and read["body"] == body, read
    # Mark-as-read has no acknowledgement, so ask the server for a fresh list.
    refreshed = await recipient.mailbox(recipient_box)
    assert next(m for m in refreshed["mails"] if m["id"] == mail_id)["checked"] & 1
    own_inbox = await sender.mailbox(box)
    assert all(m["id"] != mail_id for m in own_inbox["mails"])
    assert (await sender.read_mail(mail_id))["reason"] == "no_such_mail"
    return mail_id


def test_text_mail_is_delivered_read_and_deleted(world, query, gm, eventually, at_mailbox):
    subject = "M2 " + secrets.token_hex(4)
    body = "Hello from the abbey. Héllo! Meet at the mailbox."

    async def scenario(new_client):
        # R28: exactly one postage fee, consumed by a sink, and no gifted value.
        sender = await new_client(before_login=at_mailbox(money=30))
        recipient = await new_client(before_login=at_mailbox())
        sending_player = PlayerAPI(sender)
        receiving_player = PlayerAPI(recipient)
        mail_id = await exchange_text_mail(
            sending_player, receiving_player, recipient.character.name, subject, body
        )
        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT m.id, m.subject, m.money, m.cod, m.has_items, t.text FROM mail m "
            "JOIN item_text t ON t.id = m.item_text_id WHERE m.sender_guid = %s "
            "AND m.receiver_guid = %s AND m.subject = %s",
            sender.guid,
            recipient.guid,
            subject,
        )
        assert rows[0]["id"] == mail_id and rows[0]["text"] == body
        assert rows[0]["money"] == rows[0]["cod"] == rows[0]["has_items"] == 0

        assert (await receiving_player.delete_mail(mail_id))["result"] == "done"
        # Mail changes are saved by the session, separately from character saveall.
        await recipient.close()
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT id FROM mail WHERE id = %s",
            mail_id,
            check=lambda rows: not rows,
            before=lambda: gm.execute("saveall"),
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT money FROM characters WHERE guid = %s",
            sender.guid,
            check=lambda rows: rows == [{"money": 0}],
            before=lambda: gm.execute("saveall"),
        )
        assert query(
            "characters", "SELECT money FROM characters WHERE guid = %s", recipient.guid
        ) == [{"money": 0}]
        assert sending_player.events(("mail_sent",))[-1]["body"] == body
        assert receiving_player.events(("mail_read",))[-1]["body"] == body
        for player in (sending_player, receiving_player):
            assert not player.events(("unparsed", "client_error"))

    world(scenario)


def test_mail_failures_return_the_servers_reason(world, at_mailbox):
    async def scenario(new_client):
        sender = await new_client(before_login=at_mailbox(money=0))
        recipient = await new_client(before_login=at_mailbox())
        box = await visible_mailbox(sender)
        result = await sender.send_mail(box, sender.character.name, "Self", "Hello")
        assert result["reason"] == "cannot_send_to_self", result
        result = await sender.send_mail(box, recipient.character.name, "Postage", "Hello")
        assert result["reason"] == "not_enough_money", result
        assert sender.journal.query(["action_failed"])[-1]["reason"] == "not_enough_money"
        assert not sender.journal.query(["unparsed", "client_error"])

    world(scenario)
