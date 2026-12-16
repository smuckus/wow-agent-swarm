"""Mail is exchanged through real game clients; assertions use the saved mail rows."""

import asyncio
import secrets

import pytest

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


def test_text_mail_is_delivered_read_and_deleted(world, query, gm, eventually, at_mailbox):
    subject = "M2 " + secrets.token_hex(4)
    body = "Hello from the abbey. Héllo! Meet at the mailbox."

    async def scenario(new_client):
        # R28: exactly one postage fee, consumed by a sink; no gifted money/items.
        sender = await new_client(before_login=at_mailbox(money=30))
        recipient = await new_client(before_login=at_mailbox())
        box = await visible_mailbox(sender)
        recipient_box = await visible_mailbox(recipient)
        assert (await sender.send_mail(box, recipient.character.name, subject, body))[
            "result"
        ] == "sent"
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
        assert rows[0]["text"] == body and rows[0]["money"] == 0
        assert rows[0]["cod"] == 0 and rows[0]["has_items"] == 0
        mail_id = rows[0]["id"]
        assert await recipient.wait_until(lambda: bool(recipient.journal.query(["mail_arrived"])))
        inbox = await recipient.mailbox(recipient_box)
        assert inbox["result"] == "opened", inbox
        letter = next(m for m in inbox["mails"] if m["id"] == mail_id)
        assert letter["sender_name"] == sender.character.name and letter["subject"] == subject
        read = await recipient.read_mail(mail_id)
        assert read["result"] == "read" and read["body"] == body, read
        # Mark-as-read has no acknowledgement: ask the server for a fresh list.
        refreshed = await recipient.mailbox(recipient_box)
        assert next(m for m in refreshed["mails"] if m["id"] == mail_id)["checked"] & 1
        own_inbox = await sender.mailbox(box)
        assert all(m["id"] != mail_id for m in own_inbox["mails"])
        assert (await sender.read_mail(mail_id))["reason"] == "no_such_mail"
        assert (await recipient.delete_mail(mail_id))["result"] == "done"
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
        assert sender.journal.query(["mail_sent"])[-1]["body"] == body
        assert recipient.journal.query(["mail_read"])[-1]["body"] == body
        for client in (sender, recipient):
            assert not client.journal.query(["unparsed", "client_error"])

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
