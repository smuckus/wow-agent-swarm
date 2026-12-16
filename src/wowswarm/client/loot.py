"""Vanilla loot responses (the generated library omits most LootItem fields).

Wire layout: https://gtker.com/wow_messages/docs/smsg_loot_response.html
The error branch ends immediately after the error byte, as VMaNGOS sends it.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LootItem:
    slot: int
    item: int
    count: int
    display_id: int
    random_suffix: int
    random_property: int
    slot_type: int


@dataclass
class LootResponse:
    guid: int
    loot_method: int
    gold: int = 0
    items: list[LootItem] = field(default_factory=list)
    loot_error: int | None = None

    @classmethod
    def unpack(cls, body: bytes) -> LootResponse:
        guid, method = struct.unpack_from("<QB", body)
        if method == 0:
            if len(body) != 10:
                raise ValueError("invalid loot error size")
            return cls(guid, method, loot_error=body[9])
        gold, count = struct.unpack_from("<IB", body, 9)
        item_struct = struct.Struct("<BIIIIiB")
        if len(body) != 14 + count * item_struct.size:
            raise ValueError("invalid loot item count or size")
        items = [
            LootItem(*item_struct.unpack_from(body, 14 + i * item_struct.size))
            for i in range(count)
        ]
        return cls(guid, method, gold, items)
