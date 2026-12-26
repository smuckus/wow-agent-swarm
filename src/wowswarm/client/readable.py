"""Readable world objects and server-provided page text.

The server query response describes a game object's template data. A type 9
readable object carries its first page id in data slot 0 and the client asks
for it directly. A type 10 page goober carries the id in slot 7 and first sends
the normal game-object use packet. The client caches every page in the chain
returned for the observed page id.
"""

from __future__ import annotations

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text
from wowswarm.client.perception import interaction_blocker

READABLE_GAMEOBJECT_TYPE = 9
PAGE_GAMEOBJECT_TYPE = 10
PAGE_QUERY_TIMEOUT_S = 3.0


class ReadableMixin:
    def _init_readable(self) -> None:
        self._gameobject_info: dict[int, dict | None] = {}
        self._known_page_ids: set[int] = set()
        self.page_texts: dict[int, dict] = {}
        self.readable: dict | None = None
        self._readable_source_guid: int | None = None

    def _reset_readable_observations(self) -> None:
        self.page_texts.clear()
        self.readable = None
        self._readable_source_guid = None

    def _observe_gameobject_template(self, entry: int, message) -> None:
        if not message.name1:
            self._gameobject_info[entry] = None
            return
        raw_data = [int(value) for value in (message.raw_data or [])]
        info = {
            "type": int(message.info_type or 0),
            "display_id": int(message.display_id or 0),
            "raw_data": raw_data,
        }
        self._gameobject_info[entry] = info
        if any(
            obj.kind == "gameobject" and obj.entry == entry for obj in self.objects.objects.values()
        ):
            self._publish_gameobject_template(entry, info, message.name1)

    def _publish_gameobject_template(self, entry: int, info: dict, name: str | None) -> None:
        """A cached template alone cannot teach a route or grant access to a book."""
        page_id = self._template_page_id(info)
        if page_id > 0:
            self._known_page_ids.add(page_id)
        self._travel_on_gameobject_template(entry, info, name)

    @staticmethod
    def _template_page_id(info: dict) -> int:
        raw_data = info.get("raw_data") or []
        if info.get("type") == READABLE_GAMEOBJECT_TYPE and raw_data:
            return int(raw_data[0])
        if info.get("type") == PAGE_GAMEOBJECT_TYPE and len(raw_data) > 7:
            return int(raw_data[7])
        return 0

    async def _ensure_gameobject_info(self, entry: int, guid: int) -> dict | None:
        if entry not in self._gameobject_info:
            self._query(
                "gameobject",
                entry,
                packets.CMSG_GAMEOBJECT_QUERY,
                packets.gameobject_query(entry, guid),
            )
            await self.wait_until(
                lambda: entry in self._gameobject_info, timeout=PAGE_QUERY_TIMEOUT_S
            )
        return self._gameobject_info.get(entry)

    def _readable_result(self, page: dict) -> dict:
        result = {
            "result": "read",
            "page_id": int(page["page_id"]),
            "text": page["text"],
            "next_page_id": int(page["next_page_id"]),
        }
        if self._readable_source_guid is not None:
            result["object"] = guid_text(self._readable_source_guid)
            obj = self.objects.get(self._readable_source_guid)
            if obj is not None and obj.name:
                result["name"] = obj.name
        return result

    async def _read_page(self, page_id: int, *, action: str) -> dict:
        cached = self.page_texts.get(page_id)
        if cached is not None:
            self.readable = {**(self.readable or {}), **cached}
            return self._readable_result(cached)

        guid = self._readable_source_guid or 0
        details = {"page_id": page_id}
        if guid:
            details["object"] = guid_text(guid)
        reply = await self._game_request(
            action,
            packets.CMSG_PAGE_TEXT_QUERY,
            packets.page_text_query(page_id, guid),
            lambda p: (
                p.name == "SMSG_PAGE_TEXT_QUERY_RESPONSE" and int(p.message.page_id) == page_id
            ),
            **details,
        )
        if reply is None:
            return self._failure(action, "timeout", **details)
        page = self.page_texts.get(page_id)
        if page is None:
            page = {
                "page_id": int(reply.message.page_id),
                "text": reply.message.text,
                "next_page_id": int(reply.message.next_page_id),
            }
            self.page_texts[page_id] = page
        return self._readable_result(page)

    async def read_object(self, guid: int) -> dict:
        """Open a visible readable game object and return its first page."""
        async with self._actions:
            if self.conn is None:
                return self._failure("read_object", "not_connected", object=guid_text(guid))
            obj = self.objects.get(guid)
            if obj is None or obj.kind != "gameobject":
                return self._failure("read_object", "object_not_visible", object=guid_text(guid))
            if reason := interaction_blocker(obj):
                return self._failure("read_object", reason)
            info = await self._ensure_gameobject_info(obj.entry, guid)
            if self.objects.get(guid) is not obj:
                return self._failure("read_object", "object_not_visible")
            if reason := interaction_blocker(obj):
                return self._failure("read_object", reason)
            if info is None:
                return self._failure("read_object", "unknown_gameobject", object=guid_text(guid))
            kind = info.get("type")
            if kind not in (READABLE_GAMEOBJECT_TYPE, PAGE_GAMEOBJECT_TYPE):
                return self._failure("read_object", "not_readable", object=guid_text(guid))
            position = obj.current_position()
            if self.position is None or position is None:
                return self._failure("read_object", "no_position", object=guid_text(guid))
            distance = self.position.distance_to(position)
            if distance > 6.0:
                return self._failure(
                    "read_object",
                    "object_out_of_range",
                    object=guid_text(guid),
                    distance_yards=round(distance, 1),
                )
            page_id = self._template_page_id(info)
            if page_id <= 0:
                return self._failure("read_object", "not_readable", object=guid_text(guid))

            self._known_page_ids.add(page_id)
            self._readable_source_guid = guid
            if kind == PAGE_GAMEOBJECT_TYPE:
                reply = await self._game_request(
                    "read_object",
                    packets.CMSG_GAMEOBJ_USE,
                    packets.guid_body(guid),
                    lambda p: p.name == "SMSG_GAMEOBJECT_PAGETEXT" and int(p.message.guid) == guid,
                    object=guid_text(guid),
                    page_id=page_id,
                )
                if reply is None:
                    return self._failure(
                        "read_object", "timeout", object=guid_text(guid), page_id=page_id
                    )
            else:
                self.readable = {"guid": guid_text(guid)}
                if obj.name:
                    self.readable["name"] = obj.name
                self.journal.record("readable_opened", **self.readable)
            return await self._read_page(page_id, action="read_object")

    async def read_page(self, page_id: int) -> dict:
        """Read a page id previously received from a template or page chain."""
        async with self._actions:
            if isinstance(page_id, bool) or not isinstance(page_id, int) or page_id <= 0:
                return self._failure("read_page", "invalid_page_id")
            if page_id not in self._known_page_ids:
                return self._failure("read_page", "unknown_page", page_id=page_id)
            if self.conn is None:
                return self._failure("read_page", "not_connected", page_id=page_id)
            if page_id not in self.page_texts:
                source = (
                    self.objects.get(self._readable_source_guid)
                    if self._readable_source_guid is not None
                    else None
                )
                position = source.current_position() if source is not None else None
                if (
                    position is None
                    or self.position is None
                    or self.position.distance_to(position) > 6.0
                ):
                    return self._failure("read_page", "no_readable_open", page_id=page_id)
            return await self._read_page(page_id, action="read_page")

    def _on_SMSG_GAMEOBJECT_PAGETEXT(self, message) -> None:
        self._readable_source_guid = int(message.guid)
        obj = self.objects.get(self._readable_source_guid)
        self.readable = {"guid": guid_text(self._readable_source_guid)}
        if obj is not None and obj.name:
            self.readable["name"] = obj.name
        self.journal.record("readable_opened", **self.readable)

    def _on_SMSG_PAGE_TEXT_QUERY_RESPONSE(self, message) -> None:
        page_id = int(message.page_id)
        page = {
            "page_id": page_id,
            "text": message.text,
            "next_page_id": int(message.next_page_id),
        }
        self.page_texts[page_id] = page
        if page["next_page_id"] > 0:
            self._known_page_ids.add(page["next_page_id"])
        if self._readable_source_guid is not None:
            if self.readable is None:
                self.readable = {"guid": guid_text(self._readable_source_guid)}
            obj = self.objects.get(self._readable_source_guid)
            if obj is not None and obj.name and "name" not in self.readable:
                self.readable["name"] = obj.name
            self.readable.update(page)
            self.journal.record("page_text", **self.readable)
            self._travel_on_readable_page(page, source=self.readable)
        else:
            self.journal.record("page_text", **page)
            self._travel_on_readable_page(page)
