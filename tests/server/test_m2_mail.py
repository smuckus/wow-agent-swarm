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


def test_text_mail_is_delivered_read_and_deleted(
    world, query, gm, eventually, at_mailbox, *, scored=False
):
    subject = "M2 " + secrets.token_hex(4)
    body = "Hello from the abbey. Héllo! Meet at the mailbox."

    async def scenario(new_client):
        # R28: exactly one postage fee, consumed by a sink, and no gifted value.
        sender = await new_client(before_login=at_mailbox(money=30))
        recipient = await new_client(before_login=at_mailbox(money=30 if scored else 0))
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

        if scored:
            reply_body = "I received your letter at the mailbox."
            reply_id = await exchange_text_mail(
                receiving_player, sending_player, sender.character.name, subject, reply_body
            )
            reply = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT m.id, t.text FROM mail m JOIN item_text t ON t.id = m.item_text_id "
                "WHERE m.id = %s AND m.sender_guid = %s AND m.receiver_guid = %s "
                "AND m.subject = %s",
                reply_id,
                recipient.guid,
                sender.guid,
                subject,
            )
            assert reply == [{"id": reply_id, "text": reply_body}]
            assert (await sending_player.delete_mail(reply_id))["result"] == "done"
            await sender.close()
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT id FROM mail WHERE id = %s",
                reply_id,
                check=lambda rows: not rows,
                before=lambda: gm.execute("saveall"),
            )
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


def test_cod_attachment_payment_and_return(world, query, eventually, saveall, at_mailbox):
    postage, price = 30, 5
    cod_subject = "COD " + secrets.token_hex(4)
    return_subject = "Return " + secrets.token_hex(4)

    async def inbox(player):
        return (await player.mailbox(await observed_mailbox(player)))["mails"]

    async def wait_offline(client):
        await client.close()
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE guid = %s",
            client.guid,
            check=lambda rows: rows == [{"online": 0}],
        )

    def deliver_disposable_mail(from_guid, to_guid, mail_ids):
        # The realm's normal delivery delay is an hour for cross-account items.
        # Advance only these known letters between the disposable characters,
        # with the recipient offline so the server reloads them on next login.
        for mail_id in mail_ids:
            query(
                "characters",
                "UPDATE mail SET deliver_time = UNIX_TIMESTAMP() - 1 "
                "WHERE id = %s AND sender_guid = %s AND receiver_guid = %s",
                mail_id,
                from_guid,
                to_guid,
            )

    async def scenario(new_client):
        sender = await new_client(class_="mage", before_login=at_mailbox(money=2 * postage))
        receiver = await new_client(class_="warrior", before_login=at_mailbox(money=price))
        sending, receiving = PlayerAPI(sender), PlayerAPI(receiver)
        await wait_offline(receiver)
        box = await observed_mailbox(sending)
        assert await sender.wait_until(
            lambda: (
                sum(item["category"] == "Consumable" for item in sending.snapshot()["inventory"])
                >= 2
            )
        ), sending.snapshot()["inventory"]
        carried = {item["entry"]: item for item in sending.snapshot()["inventory"]}
        food = next(
            entry
            for entry, item in carried.items()
            if entry not in (159, 6948) and item["category"] == "Consumable"
        )
        # The test uses ordinary starting stacks. All postage and COD funds
        # stay between these two disposable accounts or enter the postage sink.
        for entry, subject, cod in ((159, cod_subject, price), (food, return_subject, 0)):
            sent = await sending.send_mail(
                box,
                receiver.character.name,
                subject,
                "Disposable test delivery",
                item=int(carried[entry]["guid"], 16),
                cod=cod,
            )
            assert sent["result"] == "sent", sent
        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT id, subject, cod, has_items FROM mail WHERE sender_guid = %s "
            "AND receiver_guid = %s AND subject IN (%s, %s)",
            sender.guid,
            receiver.guid,
            cod_subject,
            return_subject,
            check=lambda rows: len(rows) == 2,
        )
        assert {row["subject"]: row["cod"] for row in rows} == {
            cod_subject: price,
            return_subject: 0,
        }
        assert all(row["has_items"] for row in rows)
        assert sending.snapshot()["character"]["money"] == 0
        deliver_disposable_mail(sender.guid, receiver.guid, [row["id"] for row in rows])
        await wait_offline(sender)
        await receiver.reconnect()

        letters = {letter["subject"]: letter for letter in await inbox(receiving)}
        paid = letters[cod_subject]
        assert paid["cash_on_delivery_amount"] == price
        assert (await receiving.take_mail_item(paid["id"]))["result"] == "done"
        assert (await receiving.return_mail(letters[return_subject]["id"]))["result"] == "done"
        assert await receiver.wait_until(lambda: receiving.snapshot()["character"]["money"] == 0)
        receipt = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT id, money, has_items FROM mail WHERE sender_guid = %s AND receiver_guid = %s",
            receiver.guid,
            sender.guid,
            check=lambda rows: (
                any(row["money"] == price for row in rows) and any(row["has_items"] for row in rows)
            ),
            before=saveall,
        )
        deliver_disposable_mail(receiver.guid, sender.guid, [row["id"] for row in receipt])
        await sender.reconnect()
        replies = await inbox(sending)
        payment = next(letter for letter in replies if letter["money"] == price)
        returned = next(letter for letter in replies if letter["item"])
        assert (await sending.take_mail_money(payment["id"]))["result"] == "done"
        assert (await sending.take_mail_item(returned["id"]))["result"] == "done"

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT ci.guid, ci.item_id FROM character_inventory ci WHERE ci.item_guid IN (%s, %s)",
            int(carried[159]["guid"], 16) & 0xFFFFFFFF,
            int(carried[food]["guid"], 16) & 0xFFFFFFFF,
            check=lambda rows: (
                {(row["guid"], row["item_id"]) for row in rows}
                == {(receiver.guid, 159), (sender.guid, food)}
            ),
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT guid, money FROM characters WHERE guid IN (%s, %s)",
            sender.guid,
            receiver.guid,
            check=lambda rows: (
                {row["guid"]: row["money"] for row in rows}
                == {
                    sender.guid: price,
                    receiver.guid: 0,
                }
            ),
            before=saveall,
        )
        assert not sending.events(("unparsed", "client_error"))
        assert not receiving.events(("unparsed", "client_error"))

    world(scenario)
