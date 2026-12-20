"""Visible-player inspection and in-person trade in the vanilla client."""

from __future__ import annotations

import struct
from copy import deepcopy

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text
from wowswarm.client.items import EQUIPMENT_SLOT_NAMES, EQUIPMENT_SLOTS
from wowswarm.client.objects import F

CMSG_INSPECT = 0x0114
CMSG_INITIATE_TRADE = 0x0116
CMSG_BEGIN_TRADE = 0x0117
CMSG_ACCEPT_TRADE = 0x011A
CMSG_UNACCEPT_TRADE = 0x011B
CMSG_CANCEL_TRADE = 0x011C
CMSG_SET_TRADE_ITEM = 0x011D
CMSG_CLEAR_TRADE_ITEM = 0x011E
CMSG_SET_TRADE_GOLD = 0x011F
INSPECT_RANGE = 28.0
TRADE_RANGE = 11.11
TRADE_SLOTS = 7
VISIBLE_ITEM_STRIDE = F.PLAYER_VISIBLE_ITEM_2_ITEM - F.PLAYER_VISIBLE_ITEM_1_ITEM


class SocialMixin:
    def _reset_trade(self) -> None:
        self._trade = None
        self._trade_reply: str | None = None

    def _near_player(self, guid: int, radius: float):
        obj = self.objects.get(guid)
        if obj is None or obj.kind != "player" or guid == self.guid:
            return None
        position = obj.current_position()
        if (
            position is None
            or self.position is None
            or self.position.distance_to(position) > radius
        ):
            return None
        return obj

    async def inspect(self, guid: int) -> dict:
        async with self._actions:
            if self.conn is None:
                return self._failure("inspect", "not_connected")
            if self._near_player(guid, INSPECT_RANGE) is None:
                return self._failure("inspect", "player_not_nearby")
            response = await self._game_request(
                "inspect",
                CMSG_INSPECT,
                packets.guid_body(guid),
                lambda p: p.name == "SMSG_INSPECT" and p.message.guid == guid,
                timeout=4,
                target=guid_text(guid),
            )
            obj = self._near_player(guid, INSPECT_RANGE)
            if obj is None:
                return self._failure("inspect", "player_not_nearby")
            if response is None:
                return self._failure("inspect", "not_confirmed", target=guid_text(guid))
            visible = []
            for slot in EQUIPMENT_SLOTS:
                field = F.PLAYER_VISIBLE_ITEM_1_ITEM + slot * VISIBLE_ITEM_STRIDE
                entry = obj.fields.get(field, 0)
                if entry:
                    visible.append((slot, entry))
                    if entry not in self._item_info:
                        self._query(
                            "item",
                            entry,
                            packets.CMSG_ITEM_QUERY_SINGLE,
                            packets.item_query(entry, 0),
                        )
            if visible:
                await self.wait_until(
                    lambda: all(entry in self._item_info for _, entry in visible), timeout=2
                )
            if self._near_player(guid, INSPECT_RANGE) is None:
                return self._failure("inspect", "player_not_nearby")
            equipment = [
                {
                    "slot": EQUIPMENT_SLOT_NAMES[slot],
                    "entry": entry,
                    **self._item_metadata(entry),
                }
                for slot, entry in visible
            ]
            public = self.observe(guid)
            self.journal.record("inspect_result", player=public, equipment=equipment)
            return {"result": "inspected", "player": public, "equipment": equipment}

    @property
    def trade(self) -> dict | None:
        trade = self._trade
        if (
            self.conn is None
            or trade is None
            or self._near_player(trade["peer_guid"], TRADE_RANGE) is None
        ):
            return None
        return deepcopy(trade)

    def _new_trade(self, guid: int, state: str) -> None:
        self._trade_reply = None
        self._trade = {
            "peer_guid": guid,
            "peer": guid_text(guid),
            "state": state,
            "revision": self.journal.sequence + 1,
            "our_items": {},
            "their_items": {},
            "our_money": 0,
            "their_money": 0,
            "our_accepted": False,
            "their_accepted": False,
        }

    def _trade_changed(self, kind: str, **details) -> None:
        self._trade["revision"] = self.journal.sequence + 1
        self.journal.record(kind, peer=self._trade["peer"], **details)

    async def request_trade(self, guid: int) -> dict:
        async with self._actions:
            if self.conn is None:
                return self._failure("request_trade", "not_connected")
            if self._trade is not None:
                return self._failure("request_trade", "trade_in_progress")
            if self._near_player(guid, TRADE_RANGE) is None:
                return self._failure("request_trade", "player_not_nearby")
            self._new_trade(guid, "outgoing")
            self.conn.send(CMSG_INITIATE_TRADE, packets.guid_body(guid))
            self._trade_changed("trade_requested", direction="outgoing")
            await self.conn.drain()
            return {"result": "sent"}

    async def open_trade(self) -> dict:
        async with self._actions:
            trade = self.trade
            if trade is None or trade["state"] != "incoming":
                return self._failure("open_trade", "no_nearby_request")
            response = await self._game_request(
                "open_trade",
                CMSG_BEGIN_TRADE,
                b"",
                lambda p: p.name == "SMSG_TRADE_STATUS",
                timeout=5,
            )
            if response is None or self.trade is None or self.trade["state"] != "open":
                return self._failure("open_trade", self._trade_reply or "not_confirmed")
            return {"result": "opened"}

    async def offer_trade_item(self, slot: int, item: int | None) -> dict:
        async with self._actions:
            trade = self.trade
            if trade is None or trade["state"] != "open":
                return self._failure("offer_trade_item", "trade_not_open")
            if type(slot) is not int or not 0 <= slot < TRADE_SLOTS:
                return self._failure("offer_trade_item", "invalid_slot")
            if item is None:
                self.conn.send(CMSG_CLEAR_TRADE_ITEM, bytes((slot,)))
                self._trade["our_items"].pop(slot, None)
            else:
                position = self._item_position(item)
                obj = self.objects.get(item)
                if obj is None or position is None:
                    return self._failure("offer_trade_item", "item_not_owned")
                if any(
                    offer.get("guid") == guid_text(item) for offer in trade["our_items"].values()
                ):
                    return self._failure("offer_trade_item", "item_already_offered")
                self.conn.send(CMSG_SET_TRADE_ITEM, bytes((slot, *position)))
                self._trade["our_items"][slot] = {
                    "guid": guid_text(item),
                    "entry": obj.entry,
                    "transfer": slot < TRADE_SLOTS - 1,
                }
            self._trade["our_accepted"] = self._trade["their_accepted"] = False
            self._trade_changed("trade_offer_sent", slot=slot)
            await self.conn.drain()
            return {"result": "sent"}

    async def offer_trade_money(self, copper: int) -> dict:
        async with self._actions:
            if (trade := self.trade) is None or trade["state"] != "open":
                return self._failure("offer_trade_money", "trade_not_open")
            if type(copper) is not int or not 0 <= copper <= min(self.money, 0xFFFFFFFF):
                return self._failure("offer_trade_money", "invalid_money")
            self.conn.send(CMSG_SET_TRADE_GOLD, struct.pack("<I", copper))
            self._trade["our_money"] = copper
            self._trade["our_accepted"] = self._trade["their_accepted"] = False
            self._trade_changed("trade_offer_sent", money=copper)
            await self.conn.drain()
            return {"result": "sent"}

    async def accept_trade(self, revision: int | None = None) -> dict:
        async with self._actions:
            if (trade := self.trade) is None or trade["state"] != "open":
                return self._failure("accept_trade", "trade_not_open")
            if revision is None:
                revision = trade["revision"]
            if revision != trade["revision"]:
                return self._failure("accept_trade", "offer_changed", revision=trade["revision"])
            if trade["our_accepted"]:
                return {"result": "already_accepted"}
            self._trade_reply = None
            self.conn.send(CMSG_ACCEPT_TRADE, struct.pack("<I", 1))
            self._trade["our_accepted"] = True
            self.journal.record("trade_accept_sent", peer=trade["peer"], revision=revision)
            try:
                await self.sync(timeout=5)
            except TimeoutError:
                return self._failure("accept_trade", "not_confirmed")
            if self._trade_reply == "trade_complete":
                return {"result": "completed"}
            if self._trade_reply not in (None, "trade_accept"):
                return self._failure("accept_trade", self._trade_reply)
            if self._trade is None or not self._trade["our_accepted"]:
                return self._failure("accept_trade", "offer_changed")
            return {"result": "accepted"}

    async def withdraw_trade_acceptance(self) -> dict:
        async with self._actions:
            if (trade := self.trade) is None or trade["state"] != "open":
                return self._failure("withdraw_trade_acceptance", "trade_not_open")
            self.conn.send(CMSG_UNACCEPT_TRADE)
            self._trade["our_accepted"] = False
            self.journal.record("trade_acceptance_withdrawn", peer=trade["peer"])
            await self.conn.drain()
            return {"result": "sent"}

    async def cancel_trade(self) -> dict:
        async with self._actions:
            if self.conn is None:
                return self._failure("cancel_trade", "not_connected")
            if self._trade is None:
                return self._failure("cancel_trade", "no_trade")
            self.conn.send(CMSG_CANCEL_TRADE)
            await self.conn.drain()
            if not await self.wait_until(lambda: self._trade is None, timeout=5):
                return self._failure("cancel_trade", "not_confirmed")
            return {"result": "cancelled"}

    def _forget_trade_peer(self, guid: int) -> None:
        if self._trade is not None and self._trade["peer_guid"] == guid:
            self._trade = None
            self._trade_reply = "player_left_visibility"
            if self.conn is not None:
                self.conn.send(CMSG_CANCEL_TRADE)

    def _on_SMSG_TRADE_STATUS(self, message) -> None:
        status = message.status
        trade_status = wm.TradeStatus
        if status == trade_status.BEGIN_TRADE:
            if self._near_player(message.unknown1, TRADE_RANGE) is None:
                self.conn.send(CMSG_CANCEL_TRADE)
                return
            self._new_trade(message.unknown1, "incoming")
            self._trade_changed("trade_requested", direction="incoming")
            return
        if self._trade is None:
            return
        self._trade_reply = status.name.lower()
        if status == trade_status.OPEN_WINDOW:
            self._trade["state"] = "open"
            self._trade_changed("trade_opened")
        elif status == trade_status.TRADE_ACCEPT:
            self._trade["their_accepted"] = True
            self.journal.record("trade_peer_accepted", peer=self._trade["peer"])
        elif status == trade_status.BACK_TO_TRADE:
            self._trade["our_accepted"] = self._trade["their_accepted"] = False
            self._trade_changed("trade_acceptance_reset")
        else:
            self.journal.record(
                "trade_completed" if status == trade_status.TRADE_COMPLETE else "trade_closed",
                peer=self._trade["peer"],
                status=self._trade_reply,
            )
            self._trade = None

    def _on_SMSG_TRADE_STATUS_EXTENDED(self, message) -> None:
        if (trade := self.trade) is None or trade["state"] != "open":
            return
        # Vanilla writes 1 for the trader window and 0 for our own window.
        side = "their" if message.self_player else "our"
        self._trade[f"{side}_items"] = {
            item.trade_slot_number: {
                "entry": item.item,
                "count": item.stack_count,
                "transfer": item.trade_slot_number < TRADE_SLOTS - 1,
            }
            for item in message.trade_slots
            if item.item
        }
        self._trade[f"{side}_money"] = message.money_in_trade
        self._trade["our_accepted"] = self._trade["their_accepted"] = False
        self._trade_changed("trade_offer_changed", side=side)
