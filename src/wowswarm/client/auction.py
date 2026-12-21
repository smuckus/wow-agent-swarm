"""Auction-house observations and actions through the normal player UI."""

from __future__ import annotations

from copy import deepcopy

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text
from wowswarm.client.objects import UNIT_NPC_FLAG_AUCTIONEER, F
from wowswarm.client.quests import observation

AUCTION_DURATIONS = frozenset({120, 480, 1440})  # 2, 8 and 24 hours in minutes


def _result_name(value) -> str:
    name = getattr(value, "name", str(value)).lower()
    return name.removeprefix("err_")


class AuctionMixin:
    def _reset_auction_observations(self) -> None:
        self.auction_house: dict | None = None
        self._auction_listings: dict[int, dict] = {}
        self._auction_bids: dict[int, int] = {}

    def _auctioneer_error(self, auctioneer: int) -> str | None:
        creature = self.objects.get(auctioneer)
        if (
            creature is None
            or creature.kind != "creature"
            or not int(creature.fields.get(F.UNIT_NPC_FLAGS, 0)) & UNIT_NPC_FLAG_AUCTIONEER
            or int(creature.fields.get(F.UNIT_HEALTH, 1)) <= 0
        ):
            return "auctioneer_not_visible"
        position = creature.current_position()
        if position is None or self.position is None or position.distance_to(self.position) > 5:
            return "auctioneer_out_of_range"
        if self.conn is None:
            return "not_connected"
        return None

    def _require_auction(self, auctioneer: int, action: str) -> dict | None:
        if error := self._auctioneer_error(auctioneer):
            return self._failure(action, error, auctioneer=guid_text(auctioneer))
        if not self.auction_house or self.auction_house["guid"] != auctioneer:
            return self._failure(action, "auction_not_open", auctioneer=guid_text(auctioneer))
        return None

    async def open_auction(self, auctioneer: int) -> dict:
        async with self._actions:
            action = "open_auction"
            if error := self._auctioneer_error(auctioneer):
                return self._failure(action, error, auctioneer=guid_text(auctioneer))
            self.auction_house = None
            reply = await self._game_request(
                action,
                packets.MSG_AUCTION_HELLO,
                packets.guid_body(auctioneer),
                lambda p: (
                    p.name == "MSG_AUCTION_HELLO_Server" and p.message.auctioneer == auctioneer
                ),
                auctioneer=guid_text(auctioneer),
            )
            if reply is None:
                return self._failure(action, "timeout", auctioneer=guid_text(auctioneer))
            house = reply.message.auction_house
            self.auction_house = {
                "guid": auctioneer,
                "auctioneer": guid_text(auctioneer),
                "house": getattr(house, "name", str(house)).lower(),
                "house_id": int(getattr(house, "value", house)),
            }
            self.journal.record("auction_opened", **deepcopy(self.auction_house))
            return {"result": "opened", **deepcopy(self.auction_house)}

    async def _auction_rows(self, auctions) -> list[dict]:
        entries = {int(row.item) for row in auctions if row.item}
        missing = entries - self._item_info.keys()
        for entry in missing:
            self._query(
                "item",
                entry,
                packets.CMSG_ITEM_QUERY_SINGLE,
                packets.item_query(entry, 0),
            )
        if missing and self.conn is not None:
            await self.conn.drain()
            await self.wait_until(lambda: entries <= self._item_info.keys(), timeout=2.0)
        rows = []
        for row in auctions:
            entry = int(row.item)
            name = self._item_info.get(entry, {}).get("name", "")
            current_bid = int(row.highest_bid or 0)
            outbid_increment = int(row.minimum_bid or 0)
            next_bid = current_bid + outbid_increment if current_bid else int(row.start_bid)
            listing = {
                "auction_id": int(row.id),
                "item": entry,
                "name": name,
                "count": int(row.item_count),
                "owner": guid_text(int(row.item_owner)),
                "starting_bid": int(row.start_bid),
                "current_bid": current_bid,
                "next_bid": next_bid,
                "outbid_increment": outbid_increment,
                "buyout": int(row.buyout_amount),
                "time_left_ms": int(row.time_left),
                "highest_bidder": guid_text(int(row.highest_bidder))
                if row.highest_bidder
                else None,
            }
            rows.append(listing)
            self._auction_listings[listing["auction_id"]] = deepcopy(listing)
        return rows

    async def list_auctions(
        self,
        auctioneer: int,
        name: str = "",
        *,
        start: int = 0,
        min_level: int = 0,
        max_level: int = 0,
        item_slot: int = 0xFFFFFFFF,
        main_category: int = 0xFFFFFFFF,
        sub_category: int = 0xFFFFFFFF,
        quality: int = 0xFFFFFFFF,
        usable: int = 0,
    ) -> dict:
        async with self._actions:
            action = "list_auctions"
            if error := self._require_auction(auctioneer, action):
                return error
            if not isinstance(name, str) or "\0" in name:
                return self._failure(action, "invalid_name")
            if (
                isinstance(start, bool)
                or not isinstance(start, int)
                or start < 0
                or isinstance(min_level, bool)
                or isinstance(max_level, bool)
                or not 0 <= min_level <= 255
                or not 0 <= max_level <= 255
                or usable not in (0, 1)
            ):
                return self._failure(action, "invalid_filter")
            body = packets.auction_list_items(
                auctioneer,
                start=start,
                name=name,
                min_level=min_level,
                max_level=max_level,
                item_slot=item_slot,
                main_category=main_category,
                sub_category=sub_category,
                quality=quality,
                usable=usable,
            )
            reply = await self._game_request(
                action,
                packets.CMSG_AUCTION_LIST_ITEMS,
                body,
                lambda p: p.name == "SMSG_AUCTION_LIST_RESULT",
                auctioneer=guid_text(auctioneer),
                name=name,
            )
            if reply is None:
                return self._failure(action, "timeout")
            rows = await self._auction_rows(reply.message.auctions)
            result = {
                "result": "found",
                "auctions": rows,
                "total": int(reply.message.total_amount_of_auctions),
            }
            self.journal.record(
                "auction_list",
                auctioneer=guid_text(auctioneer),
                name=name,
                auctions=deepcopy(rows),
                total=result["total"],
            )
            return result

    async def list_my_auctions(self, auctioneer: int, start: int = 0) -> dict:
        async with self._actions:
            action = "list_my_auctions"
            if error := self._require_auction(auctioneer, action):
                return error
            if isinstance(start, bool) or not isinstance(start, int) or start < 0:
                return self._failure(action, "invalid_filter")
            reply = await self._game_request(
                action,
                packets.CMSG_AUCTION_LIST_OWNER_ITEMS,
                packets.auction_list_owner_items(auctioneer, start),
                lambda p: p.name == "SMSG_AUCTION_OWNER_LIST_RESULT",
                auctioneer=guid_text(auctioneer),
            )
            if reply is None:
                return self._failure(action, "timeout")
            rows = await self._auction_rows(reply.message.auctions)
            result = {
                "result": "found",
                "auctions": rows,
                "total": int(reply.message.total_amount_of_auctions),
            }
            self.journal.record(
                "auction_owner_list",
                auctioneer=guid_text(auctioneer),
                auctions=deepcopy(rows),
                total=result["total"],
            )
            return result

    async def list_bid_auctions(
        self, auctioneer: int, start: int = 0, outbid_ids: list[int] | None = None
    ) -> dict:
        async with self._actions:
            action = "list_bid_auctions"
            if error := self._require_auction(auctioneer, action):
                return error
            if isinstance(start, bool) or not isinstance(start, int) or start < 0:
                return self._failure(action, "invalid_filter")
            ids = [int(value) for value in (outbid_ids or [])]
            reply = await self._game_request(
                action,
                packets.CMSG_AUCTION_LIST_BIDDER_ITEMS,
                packets.auction_list_bidder_items(auctioneer, start, ids),
                lambda p: p.name == "SMSG_AUCTION_BIDDER_LIST_RESULT",
                auctioneer=guid_text(auctioneer),
            )
            if reply is None:
                return self._failure(action, "timeout")
            rows = await self._auction_rows(reply.message.auctions)
            result = {
                "result": "found",
                "auctions": rows,
                "total": int(reply.message.total_amount_of_auctions),
            }
            self.journal.record(
                "auction_bidder_list",
                auctioneer=guid_text(auctioneer),
                auctions=deepcopy(rows),
                total=result["total"],
            )
            return result

    def _command_error(self, action: str, reply) -> dict | None:
        message = reply.message
        result = (
            message.result2
            if message.action in (wm.AuctionCommandAction.STARTED, wm.AuctionCommandAction.REMOVED)
            else message.result
        )
        if result is None:
            return self._failure(action, "unknown_response", auction_id=int(message.auction_id))
        if getattr(result, "name", "") == "OK":
            return None
        details = {"auction_id": int(message.auction_id)}
        reason = _result_name(result)
        inventory_error = (
            message.inventory_result2
            if message.action in (wm.AuctionCommandAction.STARTED, wm.AuctionCommandAction.REMOVED)
            else message.inventory_result
        )
        if inventory_error is not None:
            reason = _result_name(inventory_error)
        if (
            message.action == wm.AuctionCommandAction.BID_PLACED
            and result == wm.AuctionCommandResult.ERR_HIGHER_BID
        ):
            details.update(
                new_bid=int(message.new_bid),
                higher_bidder=guid_text(int(message.higher_bidder)),
            )
        return self._failure(action, reason, **details)

    async def sell_auction_item(
        self,
        auctioneer: int,
        item: int,
        starting_bid: int,
        buyout: int = 0,
        duration_minutes: int = 480,
    ) -> dict:
        async with self._actions:
            action = "sell_auction_item"
            if error := self._require_auction(auctioneer, action):
                return error
            obj = self.objects.get(item)
            if (
                obj is None
                or obj.kind not in ("item", "container")
                or not obj.entry
                or self._bag_item_position(item) is None
            ):
                return self._failure(action, "item_not_in_bag", item=guid_text(item))
            if (
                isinstance(starting_bid, bool)
                or not isinstance(starting_bid, int)
                or starting_bid <= 0
                or isinstance(buyout, bool)
                or not isinstance(buyout, int)
                or buyout < 0
                or (buyout and buyout < starting_bid)
            ):
                return self._failure(action, "invalid_price")
            if duration_minutes not in AUCTION_DURATIONS:
                return self._failure(action, "invalid_duration", duration_minutes=duration_minutes)
            money_before = self.money
            reply = await self._game_request(
                action,
                packets.CMSG_AUCTION_SELL_ITEM,
                packets.auction_sell_item(auctioneer, item, starting_bid, buyout, duration_minutes),
                lambda p: (
                    p.name == "SMSG_AUCTION_COMMAND_RESULT"
                    and p.message.action == wm.AuctionCommandAction.STARTED
                ),
                auctioneer=guid_text(auctioneer),
                item=guid_text(item),
            )
            if reply is None:
                return self._failure(action, "timeout")
            if error := self._command_error(action, reply):
                return error
            await self.wait_until(lambda: self._bag_item_position(item) is None, timeout=2.0)
            result = {
                "result": "listed",
                "auction_id": int(reply.message.auction_id),
                "item": guid_text(item),
                "entry": int(obj.entry),
                "count": int(obj.fields.get(F.ITEM_STACK_COUNT, 0) or 1),
                "starting_bid": starting_bid,
                "buyout": buyout,
                "duration_minutes": duration_minutes,
                "deposit_paid": max(0, money_before - self.money),
            }
            listing = {
                "auction_id": result["auction_id"],
                "item": result["entry"],
                "name": self._item_info.get(result["entry"], {}).get("name", ""),
                "count": result["count"],
                "owner": guid_text(self.guid) if self.guid else "",
                "starting_bid": starting_bid,
                "current_bid": 0,
                "next_bid": starting_bid,
                "outbid_increment": 0,
                "buyout": buyout,
                "time_left_ms": duration_minutes * 60_000,
                "highest_bidder": None,
            }
            self._auction_listings[result["auction_id"]] = listing
            self.journal.record("auction_listed", **deepcopy(result))
            return result

    async def bid_auction(self, auctioneer: int, auction_id: int, price: int) -> dict:
        async with self._actions:
            action = "bid_auction"
            if error := self._require_auction(auctioneer, action):
                return error
            if (
                isinstance(auction_id, bool)
                or not isinstance(auction_id, int)
                or auction_id <= 0
                or isinstance(price, bool)
                or not isinstance(price, int)
                or price <= 0
            ):
                return self._failure(action, "invalid_bid")
            listing = self._auction_listings.get(auction_id, {})
            own_guid = guid_text(self.guid) if self.guid else ""
            already_highest = listing.get("highest_bidder") == own_guid
            previous_bid = int(listing.get("current_bid") or 0) if already_highest else 0
            required = price - previous_bid
            # The realm checks the full offer against liquid coin before charging the delta.
            if required <= 0 or self.money < price:
                return self._failure(
                    action,
                    "invalid_bid" if required <= 0 else "not_enough_money",
                    auction_id=auction_id,
                    price=price,
                    money=self.money,
                    minimum_balance=price,
                )
            money_before = self.money
            reply = await self._game_request(
                action,
                packets.CMSG_AUCTION_PLACE_BID,
                packets.auction_place_bid(auctioneer, auction_id, price),
                lambda p: (
                    p.name == "SMSG_AUCTION_COMMAND_RESULT"
                    and p.message.action == wm.AuctionCommandAction.BID_PLACED
                ),
                auctioneer=guid_text(auctioneer),
                auction_id=auction_id,
                price=price,
            )
            if reply is None:
                return self._failure(action, "timeout", auction_id=auction_id)
            if error := self._command_error(action, reply):
                return error
            await self.wait_until(lambda: self.money <= money_before - required, timeout=2.0)
            buyout = int(listing.get("buyout") or 0)
            bought_out = buyout > 0 and price >= buyout
            if bought_out:
                self._auction_listings.pop(auction_id, None)
                self._auction_bids.pop(auction_id, None)
            else:
                self._auction_bids[auction_id] = price
                if listing:
                    listing.update(
                        current_bid=price,
                        next_bid=price + max(1, price // 20),
                        highest_bidder=own_guid,
                    )
            result = {
                "result": "bought_out" if bought_out else "bid_placed",
                "auction_id": auction_id,
                "price": price,
                "money_spent": max(0, money_before - self.money),
            }
            self.journal.record(
                "auction_bought_out" if bought_out else "auction_bid_placed",
                **{key: value for key, value in result.items() if key != "result"},
            )
            return result

    async def cancel_auction(self, auctioneer: int, auction_id: int) -> dict:
        async with self._actions:
            action = "cancel_auction"
            if error := self._require_auction(auctioneer, action):
                return error
            if isinstance(auction_id, bool) or not isinstance(auction_id, int) or auction_id <= 0:
                return self._failure(action, "invalid_auction", auction_id=auction_id)
            reply = await self._game_request(
                action,
                packets.CMSG_AUCTION_REMOVE_ITEM,
                packets.auction_remove_item(auctioneer, auction_id),
                lambda p: (
                    p.name == "SMSG_AUCTION_COMMAND_RESULT"
                    and p.message.action == wm.AuctionCommandAction.REMOVED
                ),
                auctioneer=guid_text(auctioneer),
                auction_id=auction_id,
            )
            if reply is None:
                return self._failure(action, "timeout", auction_id=auction_id)
            if error := self._command_error(action, reply):
                return error
            self._auction_listings.pop(auction_id, None)
            self.journal.record("auction_cancelled", auction_id=auction_id)
            return {"result": "removed", "auction_id": auction_id}

    def _on_SMSG_AUCTION_OWNER_NOTIFICATION(self, m) -> None:
        self.journal.record(
            "auction_owner_notification",
            auction_id=int(m.auction_id),
            bid=int(m.bid),
            auction_out_bid=int(m.auction_out_bid),
            bidder=guid_text(int(m.bidder)),
            item=int(m.item),
            item_random_property_id=int(m.item_random_property_id),
        )

    def _on_SMSG_AUCTION_BIDDER_NOTIFICATION(self, m) -> None:
        self.journal.record(
            "auction_bidder_notification",
            house=getattr(m.auction_house, "name", str(m.auction_house)).lower(),
            auction_id=int(m.auction_id),
            bidder=guid_text(int(m.bidder)),
            won=int(m.won),
            out_bid=int(m.out_bid),
            item_template=int(m.item_template),
            item_random_property_id=int(m.item_random_property_id),
        )

    def _on_SMSG_AUCTION_REMOVED_NOTIFICATION(self, m) -> None:
        self.journal.record("auction_removed_notification", **observation(m))

    def _on_SMSG_AUCTION_COMMAND_RESULT(self, m) -> None:
        self.journal.record("auction_result", **observation(m))
