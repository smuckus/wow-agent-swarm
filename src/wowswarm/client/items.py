"""Inventory observations and item-use controls.

Policies refer to an item by the GUID the client observed. The bag and slot sent
to the server are derived from this client's player and container update fields,
never accepted from the policy.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import F

MAIN_BAG = 255
PLAYER_INVENTORY_FIELD = int(F.PLAYER_FIELD_INV_HEAD)  # GUID pairs through slot 38
INVENTORY_SLOTS = 39
EQUIPMENT_SLOT_COUNT = 19
EQUIPMENT_SLOTS = range(EQUIPMENT_SLOT_COUNT)
BAG_SLOTS = range(19, 23)
BACKPACK_SLOTS = range(23, 39)
CONTAINER_NUM_SLOTS = int(F.CONTAINER_NUM_SLOTS)
CONTAINER_FIRST_SLOT = int(F.CONTAINER_SLOT_1)
MAX_BAG_SLOTS = 64
MAX_ITEM_SPELL_SLOTS = 5
ITEM_QUALITIES = frozenset(
    {"poor", "normal", "uncommon", "rare", "epic", "legendary", "artifact"}
)
ITEM_CLASSES = {
    0: "Consumable",
    1: "Bag",
    2: "Weapon",
    3: "Gem",
    4: "Armor",
    5: "Reagent",
    6: "Projectile",
    7: "Trade goods",
    8: "Generic",
    9: "Recipe",
    10: "Money",
    11: "Quiver",
    12: "Quest item",
    13: "Key",
    14: "Permanent",
    15: "Miscellaneous",
}

ITEM_CHANGE_FIELDS = {
    int(F.ITEM_STACK_COUNT),
    int(F.ITEM_FLAGS),
    int(F.ITEM_ENCHANTMENT),
    int(F.ITEM_PROPERTY_SEED),
    int(F.ITEM_RANDOM_PROPERTIES_ID),
    int(F.ITEM_DURABILITY),
    int(F.ITEM_MAXDURABILITY),
    *(int(F.ITEM_SPELL_CHARGES) + offset for offset in range(MAX_ITEM_SPELL_SLOTS)),
}


def _unsigned(value) -> int:
    return int(value) & 0xFFFFFFFF if isinstance(value, int) and value >= 0 else 0


def _item_type(value) -> tuple[str, str]:
    if value is None:
        return "", ""
    raw = value if isinstance(value, int) else getattr(value, "value", 0)
    class_id = int(raw) & 0xFFFFFFFF if isinstance(raw, int) else 0
    category = ITEM_CLASSES.get(class_id, "")
    name = getattr(value, "name", "")
    if not name and isinstance(raw, int):
        try:
            name = wm.ItemClassAndSubClass(raw).name
        except ValueError:
            name = ""
    subtype = str(name).replace("_OBSOLETE", "").replace("_", " ")
    subtype = (
        subtype.title()
        .replace("One Handed", "One-handed")
        .replace("Two Handed", "Two-handed")
    )
    if subtype.casefold() == category.casefold():
        subtype = ""
    return category[:24], subtype[:40]


def _quality_name(value) -> str:
    if value is None:
        return ""
    if isinstance(value, int):
        try:
            value = wm.ItemQuality(value)
        except ValueError:
            return ""
    return getattr(value, "name", "").lower()


@dataclass
class ItemQueryResponse:
    """Tolerant 1.12.1 item query response for fields needed by the dashboard.

    The generated parser rejects valid ``0xFFFFFFFF`` flag values in
    AllowedClass/AllowedRace before this metadata can reach the item cache.
    """

    item: int
    class_and_sub_class: int | None = None
    name1: str | None = None
    display_id: int | None = None
    quality: int | None = None
    item_level: int | None = None
    required_level: int | None = None
    container_slots: int | None = None

    @classmethod
    def unpack(cls, body: bytes) -> ItemQueryResponse:
        if len(body) < 4:
            raise ValueError("truncated item query response")
        item = struct.unpack_from("<I", body, 0)[0]
        if len(body) == 4:
            return cls(item)
        offset = 4
        if len(body) < offset + 8:
            raise ValueError("truncated item query response")
        class_and_sub_class = struct.unpack_from("<Q", body, offset)[0]
        offset += 8
        names = []
        for _ in range(4):
            end = body.find(b"\0", offset)
            if end < 0:
                raise ValueError("unterminated item name")
            names.append(body[offset:end].decode("utf-8"))
            offset = end + 1
        if len(body) < offset + 80:
            raise ValueError("truncated item query fields")
        fields = struct.unpack_from("<20I", body, offset)
        size = offset + 80 + 304  # stats, damage, resistances, spells, bonding
        end = body.find(b"\0", size)
        if end < 0 or len(body) < end + 1 + 56:
            raise ValueError("truncated item query tail")
        return cls(
            item=item,
            class_and_sub_class=class_and_sub_class,
            name1=names[0],
            display_id=fields[0],
            quality=fields[1],
            item_level=fields[8],
            required_level=fields[9],
            container_slots=fields[19],
        )


class ItemMixin:
    def _init_items(self) -> None:
        self._item_info: dict[int, dict] = {}

    def _item_field_guid(self, item: int, field: int) -> int:
        return (item.fields.get(field, 0) & 0xFFFFFFFF) | (
            (item.fields.get(field + 1, 0) & 0xFFFFFFFF) << 32
        )

    def _item_position(self, item_guid: int) -> tuple[int, int] | None:
        """Find the server's (bag index, bag slot) for an observed item GUID."""
        me = self.me
        if me is None:
            return None

        bag_positions: dict[int, int] = {}
        for slot in range(INVENTORY_SLOTS):
            field = PLAYER_INVENTORY_FIELD + slot * 2
            occupant = self._item_field_guid(me, field)
            if occupant == item_guid:
                return MAIN_BAG, slot
            if occupant and slot in BAG_SLOTS:
                bag_positions[occupant] = slot

        for bag_guid, bag_slot in bag_positions.items():
            bag = self.objects.get(bag_guid)
            if bag is None or bag.kind != "container":
                continue
            count = bag.fields.get(CONTAINER_NUM_SLOTS, 0)
            for slot in range(min(count, MAX_BAG_SLOTS)):
                field = CONTAINER_FIRST_SLOT + slot * 2
                if self._item_field_guid(bag, field) == item_guid:
                    return bag_slot, slot
        return None

    @property
    def inventory(self) -> list[dict]:
        """Owned item observations, including the observed stack count."""
        items = []
        for obj in self.objects.objects.values():
            if obj.kind not in ("item", "container"):
                continue
            count = obj.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1
            items.append(
                {
                    "guid": guid_text(obj.guid),
                    "entry": obj.entry,
                    "type": obj.kind,
                    "count": count,
                }
            )
        items.sort(key=lambda item: item["guid"])
        return items

    def _identify_item(self, obj) -> None:
        info = self._item_info.get(obj.entry)
        if info is not None:
            obj.name = info.get("name") or None
            return
        if obj.entry:
            self._query(
                "item",
                obj.entry,
                packets.CMSG_ITEM_QUERY_SINGLE,
                packets.item_query(obj.entry, obj.guid),
            )

    def _on_SMSG_ITEM_QUERY_SINGLE_RESPONSE(self, m) -> None:
        entry = int(m.item or 0) & 0x7FFFFFFF
        self._pending_queries.discard(("item", entry))
        if not entry or not m.name1:
            return
        quality = _quality_name(m.quality)
        category, subtype = _item_type(m.class_and_sub_class)
        info = {
            "name": str(m.name1)[:64],
            "quality": quality if quality in ITEM_QUALITIES else "",
            "category": category,
            "subtype": subtype,
            "display_id": _unsigned(m.display_id),
            "item_level": _unsigned(m.item_level),
            "required_level": _unsigned(m.required_level),
            "container_slots": min(_unsigned(m.container_slots), MAX_BAG_SLOTS),
        }
        self._item_info[entry] = info
        for obj in self.objects.objects.values():
            if obj.kind in ("item", "container") and obj.entry == entry:
                obj.name = info["name"]

    def _slot_item(self, item_guid: int) -> dict | None:
        obj = self.objects.get(item_guid)
        if obj is None or obj.kind not in ("item", "container") or not obj.entry:
            return None
        count = obj.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1
        return {
            "entry": _unsigned(obj.entry),
            "count": min(max(int(count), 1), 0xFFFFFFFF),
        }

    def _item_metadata(self, entry: int) -> dict:
        info = self._item_info.get(entry, {})
        return {
            "name": str(info.get("name", ""))[:64],
            "quality": info.get("quality", ""),
            "category": str(info.get("category", ""))[:24],
            "subtype": str(info.get("subtype", ""))[:40],
            "display_id": int(info.get("display_id", 0)),
            "item_level": int(info.get("item_level", 0)),
            "required_level": int(info.get("required_level", 0)),
        }

    @property
    def inventory_view(self) -> dict:
        """Observed equipment and bag grids for the read-only dashboard view."""
        me = self.me
        equipment: list[dict | None] = [None] * EQUIPMENT_SLOT_COUNT
        backpack: list[dict | None] = [None] * 16
        bags: list[dict] = [{"name": "Backpack", "bag_entry": 0, "slots": backpack}]
        entries: set[int] = set()

        def note(item: dict | None) -> None:
            if item is not None:
                entries.add(item["entry"])

        if me is not None:
            for slot in EQUIPMENT_SLOTS:
                item = self._slot_item(
                    self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2)
                )
                equipment[slot] = item
                note(item)
            for index, slot in enumerate(BACKPACK_SLOTS):
                item = self._slot_item(
                    self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2)
                )
                backpack[index] = item
                note(item)
            for bag_number, slot in enumerate(BAG_SLOTS, start=1):
                bag_guid = self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2)
                bag = self.objects.get(bag_guid)
                if bag is None or bag.kind != "container" or not bag.entry:
                    continue
                info = self._item_info.get(bag.entry, {})
                count = bag.fields.get(CONTAINER_NUM_SLOTS, 0) or info.get("container_slots", 0)
                count = min(max(int(count), 0), MAX_BAG_SLOTS)
                slots = []
                for index in range(count):
                    field = CONTAINER_FIRST_SLOT + index * 2
                    item = self._slot_item(self._item_field_guid(bag, field))
                    slots.append(item)
                    note(item)
                bags.append(
                    {
                        "name": (info.get("name") or f"Equipped bag {bag_number}")[:64],
                        "bag_entry": int(bag.entry),
                        "slots": slots,
                    }
                )
                entries.add(int(bag.entry))

        return {
            "items": {str(entry): self._item_metadata(entry) for entry in sorted(entries)},
            "equipment": equipment,
            "bags": bags,
        }

    def _observe_item_update(self, obj, changed: dict[int, int]) -> None:
        if not changed.keys() & ITEM_CHANGE_FIELDS:
            return
        self.journal.record(
            "item_changed",
            guid=guid_text(obj.guid),
            entry=obj.entry,
            count=obj.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1,
            flags=obj.fields.get(int(F.ITEM_FLAGS), 0),
        )

    async def use_item(self, item: int, target: int | None = None, spell_index: int = 0) -> dict:
        """Use an observed inventory item, optionally on a visible unit.

        Waits until the server starts/launches the item spell or gives a concrete
        inventory or spell failure. Item charges and stacks change through normal
        server updates and remain visible in the next inventory snapshot.
        """
        async with self._actions:
            obj = self.objects.get(item)
            if obj is None or obj.kind not in ("item", "container"):
                return self._failure("use_item", "item_not_in_inventory", item=guid_text(item))
            position = self._item_position(item)
            if position is None:
                return self._failure("use_item", "item_not_in_inventory", item=guid_text(item))
            if not isinstance(spell_index, int) or not 0 <= spell_index < MAX_ITEM_SPELL_SLOTS:
                return self._failure(
                    "use_item",
                    "invalid_spell_index",
                    item=guid_text(item),
                    spell_index=spell_index,
                )
            if target is not None and not self._visible_unit(target):
                return self._failure(
                    "use_item",
                    "not_visible",
                    item=guid_text(item),
                    target=guid_text(target),
                )

            bag_index, bag_slot = position
            p = await self._game_request(
                "use_item",
                packets.CMSG_USE_ITEM,
                packets.use_item(bag_index, bag_slot, spell_index, target),
                lambda p: (
                    (
                        p.name == "SMSG_INVENTORY_CHANGE_FAILURE"
                        and p.message.result != wm.InventoryResult.NONE
                    )
                    or (
                        p.name == "SMSG_CAST_RESULT"
                        and p.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (p.name == "SMSG_SPELL_START" and p.message.caster == self.guid)
                    or (p.name == "SMSG_SPELL_GO" and p.message.caster == self.guid)
                    or (p.name == "SMSG_SPELL_FAILURE" and p.message.guid == self.guid)
                ),
            )
            if p is None:
                return self._failure("use_item", "timeout", item=guid_text(item))

            if p.name == "SMSG_INVENTORY_CHANGE_FAILURE":
                return self._failure(
                    "use_item", reason_name(p.message.result), item=guid_text(item)
                )
            if p.name == "SMSG_CAST_RESULT":
                reason = p.message.reason or p.message.result
                return self._failure("use_item", reason_name(reason), item=guid_text(item))
            if p.name == "SMSG_SPELL_FAILURE":
                return self._failure(
                    "use_item", reason_name(p.message.result), item=guid_text(item)
                )

            result = "started" if p.name == "SMSG_SPELL_START" else "launched"
            data = {
                "result": result,
                "spell": p.message.spell,
                "item": guid_text(item),
            }
            if target is not None:
                data["target"] = guid_text(target)
            self.journal.record(
                "item_use_result",
                **{key: value for key, value in data.items() if key != "result"},
                result=result,
            )
            return data
