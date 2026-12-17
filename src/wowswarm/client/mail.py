"""In-game mail. Only a visible mailbox and this character's received letters.

Text IDs cannot be queried directly through this API: read_mail takes a mail ID
from the character's inbox, and obtains its text ID from that observed letter.
"""

from __future__ import annotations

import copy
import struct
from dataclasses import dataclass

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import reason_name
from wowswarm.client.quests import observation

MAILBOX = 19


@dataclass
class MailResult:
    mail_id: int
    action: wm.MailAction
    result: wm.MailResult
    equip_error: int | None = None
    item: int | None = None
    item_count: int | None = None

    @classmethod
    async def read(cls, reader):
        mail_id = await wm.read_int(reader, 4)
        action = wm.MailAction(await wm.read_int(reader, 4))
        result = wm.MailResult(await wm.read_int(reader, 4))
        error, item, count = None, None, None
        if result == wm.MailResult.ERR_EQUIP_ERROR:
            error = await wm.read_int(reader, 4)
        elif action == wm.MailAction.ITEM_TAKEN:
            item = await wm.read_int(reader, 4)
            count = await wm.read_int(reader, 4)
        if not reader.at_eof():
            raise ValueError("trailing mail result bytes")
        return cls(mail_id, action, result, error, item, count)


class MailMixin:
    def _init_mail(self):
        self.mailbox_guid: int | None = None
        self.mails: dict[int, dict] = {}

    def _reset_mail_observations(self):
        self.mailbox_guid = None
        self.mails.clear()

    def _mailbox_error(self, guid):
        obj = self.objects.get(guid)
        if obj is None or obj.kind != "gameobject":
            return "not_visible"
        if obj.gameobject_type != MAILBOX:
            return "not_a_mailbox"
        if obj.position is None or self.position is None:
            return "no_position"
        if self.position.distance_to(obj.position) > 5:
            return "out_of_range"
        return None

    def _inbox_error(self, mail):
        error = self._mailbox_error(self.mailbox_guid)
        if error:
            return error
        if mail not in self.mails:
            return "no_such_mail"
        return None

    async def mailbox(self, guid: int) -> dict:
        async with self._actions:
            if error := self._mailbox_error(guid):
                return self._failure("mailbox", error)
            p = await self._game_request(
                "mailbox",
                packets.CMSG_GET_MAIL_LIST,
                packets.guid_body(guid),
                lambda p: p.name == "SMSG_MAIL_LIST_RESULT",
            )
            if p is None:
                return self._failure("mailbox", "timeout")
            self.mailbox_guid = guid
            # The normal name lookups made for mail senders are in the world queue.
            await self.sync()
            return {"result": "opened", "mails": copy.deepcopy(list(self.mails.values()))}

    async def send_mail(
        self,
        mailbox: int,
        recipient: str,
        subject: str,
        body: str,
        *,
        money: int = 0,
        item: int = 0,
        cod: int = 0,
    ) -> dict:
        async with self._actions:
            if error := self._mailbox_error(mailbox):
                return self._failure("send_mail", error)
            if not recipient:
                return self._failure("send_mail", "empty_recipient")
            if len(subject.encode("utf-8")) > 64:
                return self._failure("send_mail", "subject_too_long")
            if len(body.encode("utf-8")) > 500:
                return self._failure("send_mail", "body_too_long")
            if not 0 <= money <= 0x7FFFFFFF or not 0 <= cod <= 100_000_000:
                return self._failure("send_mail", "invalid_money")
            if item:
                obj = self.objects.get(item)
                if obj is None or obj.kind not in ("item", "container"):
                    return self._failure("send_mail", "item_not_in_inventory")
            wire = packets.send_mail(mailbox, recipient, subject, body, money, item, cod)
            p = await self._game_request(
                "send_mail",
                packets.CMSG_SEND_MAIL,
                wire,
                lambda p: (
                    p.name == "SMSG_SEND_MAIL_RESULT" and p.message.action == wm.MailAction.SEND
                ),
            )
            if result := self._mail_result_error("send_mail", p):
                return result
            self.journal.record(
                "mail_sent",
                recipient=recipient,
                subject=subject,
                body=body,
                money=money,
                item=item,
                cod=cod,
            )
            return {"result": "sent"}

    def _mail_result_error(self, action, p):
        if p is None:
            return self._failure(action, "timeout")
        m = p.message
        if m.result == wm.MailResult.OK:
            return None
        reason = reason_name(m.result).removeprefix("err_")
        if m.equip_error is not None:
            try:
                reason = reason_name(wm.InventoryResult(m.equip_error))
            except ValueError:
                reason = f"equip_error_{m.equip_error}"
        return self._failure(action, reason, mail_id=m.mail_id)

    async def read_mail(self, mail: int) -> dict:
        async with self._actions:
            if error := self._inbox_error(mail):
                return self._failure("read_mail", error)
            letter = self.mails[mail]
            text_id = letter["item_text_id"]
            body = ""
            if text_id:
                # An empty source GUID asks for an owned mail's text. No arbitrary
                # text-ID API is exposed, including for previously unseen letters.
                p = await self._game_request(
                    "read_mail",
                    packets.CMSG_ITEM_TEXT_QUERY,
                    struct.pack("<IQ", text_id, 0),
                    lambda p: (
                        p.name == "SMSG_ITEM_TEXT_QUERY_RESPONSE"
                        and p.message.item_text_id == text_id
                    ),
                )
                if p is None:
                    return self._failure("read_mail", "timeout")
                body = p.message.text
            elif letter["mail_template_id"]:
                return self._failure("read_mail", "template_text_unavailable")
            assert self.conn is not None
            self.conn.send(
                packets.CMSG_MAIL_MARK_AS_READ, packets.quest_at(self.mailbox_guid, mail)
            )
            await self.conn.drain()
            self.journal.record("mail_read", mail_id=mail, subject=letter["subject"], body=body)
            return {"result": "read", **copy.deepcopy(letter), "body": body}

    async def _mail_action(self, action, opcode, mail, response_action):
        if error := self._inbox_error(mail):
            return self._failure(action, error)
        p = await self._game_request(
            action,
            opcode,
            packets.quest_at(self.mailbox_guid, mail),
            lambda p: (
                p.name == "SMSG_SEND_MAIL_RESULT"
                and p.message.mail_id == mail
                and p.message.action == response_action
            ),
        )
        if result := self._mail_result_error(action, p):
            return result
        if response_action in (wm.MailAction.DELETED, wm.MailAction.RETURNED_TO_SENDER):
            self.mails.pop(mail, None)
        elif response_action == wm.MailAction.MONEY_TAKEN:
            self.mails[mail]["money"] = 0
        elif response_action == wm.MailAction.ITEM_TAKEN:
            self.mails[mail]["item"] = 0
            self.mails[mail]["item_stack_size"] = 0
            self.mails[mail]["cash_on_delivery_amount"] = 0
        self.journal.record("mail_changed", operation=action, **observation(p.message))
        return {**observation(p.message), "result": "done"}

    async def take_mail_money(self, mail: int) -> dict:
        async with self._actions:
            return await self._mail_action(
                "take_mail_money", packets.CMSG_MAIL_TAKE_MONEY, mail, wm.MailAction.MONEY_TAKEN
            )

    async def take_mail_item(self, mail: int) -> dict:
        async with self._actions:
            return await self._mail_action(
                "take_mail_item", packets.CMSG_MAIL_TAKE_ITEM, mail, wm.MailAction.ITEM_TAKEN
            )

    async def delete_mail(self, mail: int) -> dict:
        async with self._actions:
            return await self._mail_action(
                "delete_mail", packets.CMSG_MAIL_DELETE, mail, wm.MailAction.DELETED
            )

    async def return_mail(self, mail: int) -> dict:
        async with self._actions:
            return await self._mail_action(
                "return_mail",
                packets.CMSG_MAIL_RETURN_TO_SENDER,
                mail,
                wm.MailAction.RETURNED_TO_SENDER,
            )

    def _on_SMSG_MAIL_LIST_RESULT(self, m):
        self.mails = {}
        for mail in m.mails:
            letter = observation(mail)
            letter["id"] = letter.pop("message_id")
            # This field is a bitmask (read/returned/body), not a timestamp.
            letter["checked"] = letter.pop("checked_timestamp")
            if mail.sender:
                name = self._player_names.get(mail.sender)
                if name:
                    letter["sender_name"] = name
                else:
                    self._query_name(mail.sender)
            self.mails[mail.message_id] = letter
        self.journal.record("mail_list", mails=copy.deepcopy(list(self.mails.values())))

    def _on_SMSG_RECEIVED_MAIL(self, m):
        self.journal.record("mail_arrived")

    def _on_SMSG_SEND_MAIL_RESULT(self, m):
        self.journal.record("mail_result", **observation(m))

    def _on_SMSG_ITEM_TEXT_QUERY_RESPONSE(self, m):
        self.journal.record("mail_text", item_text_id=m.item_text_id, text=m.text)
