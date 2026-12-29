"""Inventory observations and item-use controls.

Policies refer to an item by the GUID the client observed. The bag and slot sent
to the server are derived from this client's player and container update fields,
never accepted from the policy.
"""

from __future__ import annotations

import asyncio
import math
import struct
import time
from dataclasses import dataclass
from functools import lru_cache

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.dbc import dbc_version
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR, F
from wowswarm.client.perception import interaction_blocker
from wowswarm.client.spells import describe_spells, load_spell_catalog

ITEM_SPELL_ON_USE = 0

MAIN_BAG = 255
PLAYER_INVENTORY_FIELD = int(F.PLAYER_FIELD_INV_HEAD)  # GUID pairs through slot 38
INVENTORY_SLOTS = 39
EQUIPMENT_SLOT_COUNT = 19
EQUIPMENT_SLOTS = range(EQUIPMENT_SLOT_COUNT)
EQUIPMENT_SLOT_NAMES = (
    "head",
    "neck",
    "shoulders",
    "shirt",
    "chest",
    "waist",
    "legs",
    "boots",
    "wrist",
    "hands",
    "ring1",
    "ring2",
    "trinket1",
    "trinket2",
    "back",
    "main_hand",
    "off_hand",
    "ranged",
    "tabard",
)
BAG_SLOTS = range(19, 23)
BACKPACK_SLOTS = range(23, 39)
CONTAINER_NUM_SLOTS = int(F.CONTAINER_NUM_SLOTS)
CONTAINER_FIRST_SLOT = int(F.CONTAINER_SLOT_1)
MAX_BAG_SLOTS = 64
MAX_ITEM_SPELL_SLOTS = 5
BUYBACK_SLOT_COUNT = 12
BUYBACK_ITEM_FIELD = int(F.PLAYER_FIELD_INV_VENDOR_BUYBACK_1)
BUYBACK_PRICE_FIELD = int(F.PLAYER_FIELD_BUYBACK_PRICE_1)
FIRST_BUYBACK_SLOT = wm.BuybackSlot.SLOT1.value
ITEM_QUALITIES = frozenset({"poor", "normal", "uncommon", "rare", "epic", "legendary", "artifact"})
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
SELL_RESULT_REASONS = {
    0: "sold",
    1: "cant_find_item",
    2: "cant_sell_item",
    3: "cant_find_vendor",
    4: "you_dont_own_that_item",
    5: "unknown_sell_error",
    6: "only_empty_bag",
}


@lru_cache(maxsize=8)
def _durability_table(version, format):
    if not version:
        return {}
    try:
        data = version[0].read_bytes()
        tag, n, fields, size, strings = struct.unpack_from("<4s4I", data)
        row = struct.Struct(format)
        if (
            tag != b"WDBC"
            or size != row.size
            or size != fields * 4
            or len(data) != 20 + n * size + strings
        ):
            return {}
        return {key: values for key, *values in row.iter_unpack(data[20 : 20 + n * size])}
    except (OSError, struct.error):
        return {}


def repair_rate(item, data_dir):
    """Undiscounted copper per point from the two build-5875 client tables."""
    raw = getattr(item.class_and_sub_class, "value", item.class_and_sub_class)
    quality = getattr(item.quality, "value", item.quality)
    if not isinstance(raw, int) or not isinstance(quality, int):
        return None
    category, subtype = raw & 0xFFFFFFFF, raw >> 32
    if category == 2 and 0 <= subtype < 21:
        column = subtype
    elif category == 4 and 0 <= subtype < 8:
        column = subtype + 21
    else:
        return None
    costs = _durability_table(dbc_version("DurabilityCosts.dbc", data_dir), "<30I").get(
        item.item_level
    )
    modifier = _durability_table(dbc_version("DurabilityQuality.dbc", data_dir), "<If").get(
        (quality + 1) * 2
    )
    if costs and modifier and math.isfinite(modifier[0]) and modifier[0] >= 0:
        return costs[column] * modifier[0]
    return None


def _item_wear(obj) -> dict:
    """Client-observed durability for one owned item or container."""
    max_durability = int(obj.fields.get(int(F.ITEM_MAXDURABILITY), 0) or 0)
    durability = int(obj.fields.get(int(F.ITEM_DURABILITY), 0) or 0)
    durability = max(0, min(durability, max_durability)) if max_durability > 0 else 0
    return {
        "durability": durability,
        "max_durability": max_durability,
        "broken": max_durability > 0 and durability == 0,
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
        subtype.title().replace("One Handed", "One-handed").replace("Two Handed", "Two-handed")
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
    sell_price: int | None = None
    inventory_type: int | None = None
    item_level: int | None = None
    required_level: int | None = None
    requirements: dict | None = None
    container_slots: int | None = None
    weapon_delay_ms: int = 0
    stat_bonuses: tuple[tuple[int, int], ...] = ()
    damage: tuple[tuple[float, float, int], ...] = ()
    resistances: tuple[int, ...] = ()
    item_spells: tuple[tuple[int, int, int, int, int, int], ...] = ()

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
        stats_offset = offset + 80
        damage_offset = stats_offset + 80
        resistance_offset = damage_offset + 60
        spells_offset = resistance_offset + 40
        return cls(
            item=item,
            class_and_sub_class=class_and_sub_class,
            name1=names[0],
            display_id=fields[0],
            quality=fields[1],
            sell_price=fields[4],
            inventory_type=fields[5],
            item_level=fields[8],
            required_level=fields[9],
            requirements=dict(
                zip(
                    (
                        "class_mask",
                        "race_mask",
                        "level",
                        "skill",
                        "skill_rank",
                        "spell",
                        "honor_rank",
                        "city_rank",
                        "reputation_faction",
                        "reputation_rank",
                    ),
                    fields[6:8] + fields[9:17],
                    strict=True,
                )
            ),
            container_slots=fields[19],
            weapon_delay_ms=struct.unpack_from("<I", body, resistance_offset + 28)[0],
            stat_bonuses=tuple(
                (stat, amount)
                for stat, amount in struct.iter_unpack("<Ii", body[stats_offset:damage_offset])
                if amount
            ),
            damage=tuple(
                (low, high, school)
                for low, high, school in struct.iter_unpack(
                    "<ffI", body[damage_offset:resistance_offset]
                )
                if low or high
            ),
            resistances=struct.unpack_from("<7I", body, resistance_offset),
            item_spells=tuple(
                effect
                for effect in struct.iter_unpack(
                    "<IIiiIi", body[spells_offset : spells_offset + 120]
                )
                if effect[0]
            ),
        )


@dataclass(frozen=True)
class SellItemResponse:
    """1.12 SMSG_SELL_ITEM; a zero result is a successful sale."""

    guid: int
    item: int
    result: int

    @classmethod
    def unpack(cls, body: bytes) -> SellItemResponse:
        if len(body) != 17:
            raise ValueError("invalid sell item response length")
        guid, item, result = struct.unpack("<QQB", body)
        return cls(guid=guid, item=item, result=result)

    @property
    def reason(self) -> str:
        return SELL_RESULT_REASONS.get(self.result, "unknown_sell_error")


class ItemMixin:
    def _init_items(self) -> None:
        self._item_info: dict[int, dict] = {}
        self._vendor_inventory: tuple[int, set[int]] | None = None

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

    def _bag_item_position(self, item_guid: int) -> tuple[int, int] | None:
        """Find an item position that may be destroyed from the backpack or a bag."""
        me = self.me
        if me is None:
            return None
        for slot in BACKPACK_SLOTS:
            field = PLAYER_INVENTORY_FIELD + slot * 2
            if self._item_field_guid(me, field) == item_guid:
                return MAIN_BAG, slot
        for bag_slot in BAG_SLOTS:
            field = PLAYER_INVENTORY_FIELD + bag_slot * 2
            bag_guid = self._item_field_guid(me, field)
            if not bag_guid:
                continue
            bag = self.objects.get(bag_guid)
            if bag is None or bag.kind != "container":
                continue
            count = bag.fields.get(CONTAINER_NUM_SLOTS, 0)
            for slot in range(min(count, MAX_BAG_SLOTS)):
                container_field = CONTAINER_FIRST_SLOT + slot * 2
                if self._item_field_guid(bag, container_field) == item_guid:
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
                    **_item_wear(obj),
                }
            )
        items.sort(key=lambda item: item["guid"])
        return items

    @property
    def carried_inventory(self) -> list[dict]:
        """Items in equipment slots, the backpack, or equipped bags."""
        items = []
        for item in self.inventory:
            position = self._item_position(int(item["guid"], 16))
            if position is None:
                continue
            bag, slot = position
            items.append(
                {
                    **item,
                    **self._item_metadata(item["entry"]),
                    **(
                        {"sell_price": price}
                        if (price := self._item_info.get(item["entry"], {}).get("sell_price"))
                        else {}
                    ),
                    **(
                        {"equipped_bag": True, "bag_slot": slot}
                        if bag == MAIN_BAG and slot in BAG_SLOTS
                        else {}
                    ),
                }
            )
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
        raw = getattr(m.class_and_sub_class, "value", m.class_and_sub_class)
        info = {
            "class_and_subclass": raw,
            "name": str(m.name1)[:64],
            "quality": quality if quality in ITEM_QUALITIES else "",
            "category": category,
            "subtype": subtype,
            "display_id": _unsigned(m.display_id),
            "sell_price": _unsigned(getattr(m, "sell_price", 0)),
            "inventory_type": _unsigned(getattr(m, "inventory_type", 0)),
            "item_level": _unsigned(m.item_level),
            "required_level": _unsigned(m.required_level),
            "container_slots": min(_unsigned(m.container_slots), MAX_BAG_SLOTS),
        }
        if (rate := repair_rate(m, self.settings.data_dir)) is not None:
            info["repair_rate"] = rate
        for key in ("requirements", "weapon_delay_ms"):
            if (value := getattr(m, key, None)) is not None:
                info[key] = value
        for key in ("stat_bonuses", "damage", "resistances", "item_spells"):
            if value := getattr(m, key, ()):
                info[key] = value
        # Resolve the tooltip once, when the item query arrives. Only expose
        # the activation the default use_item action can actually invoke.
        for spell_id, trigger, *_ in info.get("item_spells", ()):
            if trigger != ITEM_SPELL_ON_USE:
                continue
            spell = load_spell_catalog(self.settings.data_dir).get(spell_id)
            if spell:
                [tooltip] = describe_spells([spell_id], data_dir=self.settings.data_dir)
                info["activation"] = dict(
                    spell=spell_id,
                    description=tooltip["description"],
                    implicit=spell.caster_only or spell.around_caster or spell.nearby_entry,
                    proximity=spell.around_caster or spell.nearby_entry,
                    range_yards=tooltip.get("max_range_yards"),
                )
            break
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

    def _item_metadata(self, entry: int, *, player_details: bool = True) -> dict:
        info = self._item_info.get(entry, {})
        return {
            "name": str(info.get("name", ""))[:64],
            "quality": info.get("quality", ""),
            "category": str(info.get("category", ""))[:24],
            "subtype": str(info.get("subtype", ""))[:40],
            "display_id": int(info.get("display_id", 0)),
            "item_level": int(info.get("item_level", 0)),
            "required_level": int(info.get("required_level", 0)),
            **(
                {"inventory_type": info["inventory_type"]}
                if player_details and info.get("inventory_type")
                else {}
            ),
            **{
                key: dict(info[key]) if key == "activation" else info[key]
                for key in (
                    "stat_bonuses",
                    "damage",
                    "resistances",
                    "item_spells",
                    "activation",
                    "requirements",
                    "weapon_delay_ms",
                )
                if player_details and key in info
            },
        }

    def _equipment_guid(self, slot: int) -> int:
        me = self.me
        if me is None:
            return 0
        return self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2)

    def _equipped_slot(self, item_guid: int) -> int | None:
        for slot in EQUIPMENT_SLOTS:
            if self._equipment_guid(slot) == item_guid:
                return slot
        return None

    def _equipment_guids(self) -> dict[int, int]:
        return {slot: guid for slot in EQUIPMENT_SLOTS if (guid := self._equipment_guid(slot))}

    def storage_capacity(self, inventory: list[dict]) -> dict:
        free = sum(not self._equipment_guid(slot) for slot in BACKPACK_SLOTS)
        empty_bag_slots = 0
        for slot in BAG_SLOTS:
            guid = self._equipment_guid(slot)
            if not guid:
                empty_bag_slots += 1
                continue
            bag = self.objects.get(guid)
            if bag is None or bag.kind != "container":
                continue
            size = bag.fields.get(CONTAINER_NUM_SLOTS, 0) or self._item_info.get(
                bag.entry,
                {},
            ).get("container_slots", 0)
            free += sum(
                not self._item_field_guid(bag, CONTAINER_FIRST_SLOT + index * 2)
                for index in range(min(max(int(size), 0), MAX_BAG_SLOTS))
            )
        return {
            "free_slots": free,
            "empty_bag_slots": empty_bag_slots,
            "bags_to_equip": [
                {
                    "name": row.get("name"),
                    "entry": row["entry"],
                    "adds_slots": self._item_info[row["entry"]]["container_slots"],
                }
                for row in inventory
                if row.get("category") == "Bag"
                and self._item_info.get(row["entry"], {}).get("container_slots")
                and self._bag_item_position(int(row["guid"], 16)) is not None
            ]
            if empty_bag_slots
            else [],
        }

    def _empty_storage_position(self, exclude: int | None = None) -> tuple[int, int] | None:
        """First empty backpack slot, then first empty slot in an equipped bag."""
        me = self.me
        if me is None:
            return None
        for slot in BACKPACK_SLOTS:
            if not self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2):
                return MAIN_BAG, slot
        for bag_slot in BAG_SLOTS:
            bag_guid = self._item_field_guid(me, PLAYER_INVENTORY_FIELD + bag_slot * 2)
            if not bag_guid or bag_guid == exclude:
                continue
            bag = self.objects.get(bag_guid)
            if bag is None or bag.kind != "container":
                continue
            count = min(max(int(bag.fields.get(CONTAINER_NUM_SLOTS, 0)), 0), MAX_BAG_SLOTS)
            for index in range(count):
                if not self._item_field_guid(bag, CONTAINER_FIRST_SLOT + index * 2):
                    return bag_slot, index
        return None

    @property
    def equipment(self) -> list[dict | None]:
        """Owned equipment slots and their client-observed item metadata."""
        slots: list[dict | None] = [None] * EQUIPMENT_SLOT_COUNT
        for slot in EQUIPMENT_SLOTS:
            guid = self._equipment_guid(slot)
            obj = self.objects.get(guid)
            if obj is None or obj.kind not in ("item", "container") or not obj.entry:
                continue
            count = obj.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1
            slots[slot] = {
                "slot": slot,
                "slot_name": EQUIPMENT_SLOT_NAMES[slot],
                "guid": guid_text(guid),
                "entry": _unsigned(obj.entry),
                "count": min(max(int(count), 1), 0xFFFFFFFF),
                **_item_wear(obj),
                **self._item_metadata(obj.entry),
            }
            rate = self._item_info.get(obj.entry, {}).get("repair_rate")
            lost = slots[slot]["max_durability"] - slots[slot]["durability"]
            if rate is not None and lost > 0:
                slots[slot]["base_repair_copper"] = max(1, int(rate * lost + 0.5))
        return slots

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
                item = self._slot_item(self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2))
                equipment[slot] = item
                note(item)
            for index, slot in enumerate(BACKPACK_SLOTS):
                item = self._slot_item(self._item_field_guid(me, PLAYER_INVENTORY_FIELD + slot * 2))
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
            "items": {
                str(entry): self._item_metadata(entry, player_details=False)
                for entry in sorted(entries)
            },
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
            **_item_wear(obj),
        )

    def _on_SMSG_SELL_ITEM(self, message) -> None:
        raw_result = getattr(message, "result", 0)
        result = int(getattr(raw_result, "value", raw_result))
        self.journal.record(
            "sell_item_result",
            vendor=guid_text(int(getattr(message, "guid", 0) or 0)),
            item=guid_text(int(getattr(message, "item", 0) or 0)),
            result=result,
            reason=SELL_RESULT_REASONS.get(result, "unknown_sell_error"),
        )

    async def use_item(self, item: int, target: int | None = None, spell_index: int = 0) -> dict:
        """Use an observed inventory item, optionally on a visible unit or gameobject.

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
            if target is not None:
                spells = self._item_info.get(obj.entry, {}).get("item_spells", ())
                on_use = [effect[0] for effect in spells if effect[1] == ITEM_SPELL_ON_USE]
                if on_use:
                    catalog = load_spell_catalog(self.settings.data_dir)
                    if all(
                        (spell := catalog.get(ident)) is not None
                        and (spell.caster_only or spell.around_caster)
                        for ident in on_use
                    ):
                        if target != self.guid:
                            return self._failure(
                                "use_item",
                                "item_requires_implicit_target",
                                item=guid_text(item),
                                target=guid_text(target),
                            )
                        target = None
            target_flags = None
            if target is not None:
                observed = self.objects.get(target)
                if observed is not None and observed.kind == "gameobject":
                    if (reason := interaction_blocker(observed)) and reason != "locked":
                        return self._failure("use_item", reason)
                    target_flags = packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED
                elif not self._visible_unit(target):
                    return self._failure(
                        "use_item", "not_visible", item=guid_text(item), target=guid_text(target)
                    )

            bag_index, bag_slot = position
            p = await self._game_request(
                "use_item",
                packets.CMSG_USE_ITEM,
                packets.use_item(
                    bag_index, bag_slot, spell_index, target, target_flags=target_flags
                ),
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
                entry=int(obj.entry),
                item_name=self._item_info.get(obj.entry, {}).get("name") or obj.name,
                position=self.position.rounded() if self.position else None,
            )
            self._travel_on_item_use(int(obj.entry), int(p.message.spell))
            return data

    async def destroy_item(self, item: int, count: int | None = None) -> dict:
        """Destroy part or all of an observed bag item after player confirmation."""
        async with self._actions:
            obj = self.objects.get(item)
            if obj is None or obj.kind != "item":
                return self._failure("destroy_item", "item_not_in_bag", item=guid_text(item))
            position = self._bag_item_position(item)
            if position is None:
                return self._failure("destroy_item", "item_not_in_bag", item=guid_text(item))
            stack_count = obj.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1
            if count is None:
                amount = stack_count
            elif (
                isinstance(count, bool)
                or not isinstance(count, int)
                or not 1 <= count <= stack_count
            ):
                return self._failure(
                    "destroy_item",
                    "invalid_count",
                    item=guid_text(item),
                    count=count,
                )
            else:
                amount = count
            if self.conn is None:
                return self._failure("destroy_item", "not_connected", item=guid_text(item))
            bag_index, bag_slot = position
            self.journal.record(
                "action_sent",
                action="destroy_item",
                item=guid_text(item),
                count=amount,
            )
            self.conn.send(
                packets.CMSG_DESTROYITEM,
                packets.destroy_item(bag_index, bag_slot, amount),
            )
            await self.conn.drain()

            def changed() -> bool:
                current = self.objects.get(item)
                if current is None:
                    return True
                current_count = current.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1
                return current_count < stack_count

            if not await self.wait_until(changed, timeout=3.0):
                return self._failure("destroy_item", "no_inventory_update", item=guid_text(item))
            self.journal.record(
                "item_destroyed",
                item=guid_text(item),
                entry=obj.entry,
                count=amount,
            )
            return {
                "result": "destroyed",
                "item": guid_text(item),
                "entry": obj.entry,
                "count": amount,
            }

    async def equip_item(self, item: int, slot: int | None = None) -> dict:
        """Equip a carried item, choosing its slot or swapping into an explicit slot."""
        async with self._actions:
            action = "equip_item"
            obj = self.objects.get(item)
            position = self._bag_item_position(item)
            if (
                obj is None
                or obj.kind not in ("item", "container")
                or not obj.entry
                or position is None
            ):
                return self._failure(action, "item_not_in_bag", item=guid_text(item))
            if slot is not None and (
                isinstance(slot, bool)
                or not isinstance(slot, int)
                or not 0 <= slot < EQUIPMENT_SLOT_COUNT
            ):
                return self._failure(action, "invalid_slot", item=guid_text(item), slot=slot)
            if self.conn is None:
                return self._failure(action, "not_connected", item=guid_text(item))

            item_text = guid_text(item)
            before = self._equipment_guids()
            bag_slot = None
            if slot is None and self._item_info.get(obj.entry, {}).get("category") == "Bag":
                bag_slot = next(
                    (bag_slot for bag_slot in BAG_SLOTS if not self._equipment_guid(bag_slot)), None
                )
                if bag_slot is None:
                    return self._failure(action, "no_empty_bag_slot", item=item_text)
                slot = bag_slot
            if slot is None:
                opcode = packets.CMSG_AUTOEQUIP_ITEM
                body = packets.auto_equip_item(*position)

                def completed_or_failed(packet) -> bool:
                    return (
                        packet.name == "SMSG_INVENTORY_CHANGE_FAILURE"
                        or self._equipped_slot(item) is not None
                    )

            else:
                destination = (MAIN_BAG, slot)
                opcode = packets.CMSG_SWAP_ITEM
                body = packets.swap_item(MAIN_BAG, slot, *position)

                def completed_or_failed(packet) -> bool:
                    return (
                        packet.name == "SMSG_INVENTORY_CHANGE_FAILURE"
                        or self._item_position(item) == destination
                    )

            reply = await self._game_request(
                action,
                opcode,
                body,
                completed_or_failed,
                item=item_text,
            )
            if reply is None:
                return self._failure(action, "timeout", item=item_text)
            if reply.name == "SMSG_INVENTORY_CHANGE_FAILURE":
                return self._failure(action, reason_name(reply.message.result), item=item_text)
            equipped_slot = (
                bag_slot
                if bag_slot is not None and self._equipment_guid(bag_slot) == item
                else self._equipped_slot(item)
            )
            if equipped_slot is None:
                return self._failure(action, "no_equipment_update", item=item_text)
            result = {
                "result": "equipped",
                "item": item_text,
                "entry": _unsigned(obj.entry),
                "slot": equipped_slot,
                "slot_name": (
                    f"bag {equipped_slot - BAG_SLOTS.start + 1}"
                    if bag_slot is not None
                    else EQUIPMENT_SLOT_NAMES[equipped_slot]
                ),
            }
            replaced = before.get(equipped_slot)
            if replaced is not None and replaced != item:
                result["replaced"] = guid_text(replaced)
            self.journal.record(
                "item_equipped",
                **{key: value for key, value in result.items() if key != "result"},
            )
            return result

    async def unequip_item(self, item: int) -> dict:
        """Move an equipped item into the first empty backpack or bag slot."""
        async with self._actions:
            action = "unequip_item"
            obj = self.objects.get(item)
            equipped_slot = self._equipped_slot(item)
            if (
                obj is None
                or obj.kind not in ("item", "container")
                or not obj.entry
                or equipped_slot is None
            ):
                return self._failure(action, "item_not_equipped", item=guid_text(item))
            if self.conn is None:
                return self._failure(action, "not_connected", item=guid_text(item))
            destination = self._empty_storage_position(exclude=item)
            if destination is None:
                return self._failure(action, "no_empty_slot", item=guid_text(item))

            item_text = guid_text(item)
            dest_bag, dest_slot = destination

            def completed_or_failed(packet) -> bool:
                return (
                    packet.name == "SMSG_INVENTORY_CHANGE_FAILURE"
                    or self._item_position(item) == destination
                )

            reply = await self._game_request(
                action,
                packets.CMSG_SWAP_ITEM,
                packets.swap_item(dest_bag, dest_slot, MAIN_BAG, equipped_slot),
                completed_or_failed,
                item=item_text,
            )
            if reply is None:
                return self._failure(action, "timeout", item=item_text)
            if reply.name == "SMSG_INVENTORY_CHANGE_FAILURE":
                return self._failure(action, reason_name(reply.message.result), item=item_text)
            result = {
                "result": "unequipped",
                "item": item_text,
                "entry": _unsigned(obj.entry),
                "slot": equipped_slot,
                "slot_name": EQUIPMENT_SLOT_NAMES[equipped_slot],
            }
            self.journal.record(
                "item_unequipped",
                **{key: value for key, value in result.items() if key != "result"},
            )
            return result

    def _resolve_vendor(self, vendor: int | None, action: str) -> tuple[object | None, dict | None]:
        if self.position is None:
            return None, self._failure(action, "no_position")
        if vendor is None:
            candidates = [
                obj
                for obj in self.objects.nearby(self.position, 10.0, exclude=self.guid)
                if obj.kind == "creature"
                and int(obj.fields.get(int(F.UNIT_NPC_FLAGS), 0)) & UNIT_NPC_FLAG_VENDOR
                and int(obj.fields.get(int(F.UNIT_HEALTH), 1)) > 0
            ]
            if not candidates:
                return None, self._failure(action, "vendor_not_visible")
            return candidates[0], None
        obj = self.objects.get(vendor)
        if (
            obj is None
            or obj.kind != "creature"
            or not (int(obj.fields.get(int(F.UNIT_NPC_FLAGS), 0)) & UNIT_NPC_FLAG_VENDOR)
            or int(obj.fields.get(int(F.UNIT_HEALTH), 1)) <= 0
        ):
            return None, self._failure(action, "vendor_not_visible", vendor=guid_text(vendor))
        position = obj.current_position()
        distance = self.position.distance_to(position) if position is not None else None
        if distance is None or distance > 5.0:
            return None, self._failure(
                action,
                "vendor_out_of_range",
                vendor=guid_text(vendor),
                distance_yards=round(distance, 1) if distance is not None else None,
            )
        return obj, None

    async def list_vendor_stock(self, vendor: int) -> dict:
        """Open a visible vendor's catalogue and remember the server's offers."""
        async with self._actions:
            action = "list_vendor_stock"
            _, error = self._resolve_vendor(vendor, action)
            if error is not None:
                return error
            self._vendor_inventory = None
            if self.conn is None:
                return self._failure(action, "not_connected")
            reply = await self._game_request(
                action,
                packets.CMSG_LIST_INVENTORY,
                packets.guid_body(vendor),
                lambda p: (
                    (p.name == "SMSG_LIST_INVENTORY" and p.message.vendor == vendor)
                    or (p.name == "SMSG_SELL_ITEM" and p.message.item == 0)
                ),
                vendor=guid_text(vendor),
            )
            if reply is None:
                return self._failure(action, "timeout")
            if reply.name == "SMSG_SELL_ITEM":
                return self._failure(action, reply.message.reason)
            return await self._observe_vendor_stock(reply.message)

    async def _observe_vendor_stock(self, vendor_list) -> dict:
        vendor = vendor_list.vendor
        stock = {
            row.item: {
                # The generated reader calls the vendor slot "item_stack_count"
                # and the bundle size "durability".
                "slot": row.item_stack_count,
                "entry": row.item,
                "display_id": row.item_display_id,
                "available": None if row.max_items == 0xFFFFFFFF else row.max_items,
                "price": row.price,
                "max_durability": row.max_durability,
                "bundle_size": row.durability,
            }
            for row in vendor_list.items
        }
        self._vendor_inventory = (vendor, set(stock))
        for entry in stock.keys() - self._item_info.keys():
            self._query("item", entry, packets.CMSG_ITEM_QUERY_SINGLE, packets.item_query(entry, 0))
        if stock.keys() - self._item_info.keys():
            await self.conn.drain()
            await self.wait_until(lambda: stock.keys() <= self._item_info.keys(), timeout=2.0)
        items = [
            {**row, "name": self._item_info.get(entry, {}).get("name")}
            for entry, row in stock.items()
        ]
        self.journal.record("vendor_stock", vendor=guid_text(vendor), items=items)
        return {
            "result": "opened",
            "vendor": guid_text(vendor),
            "items": [row.copy() for row in items],
        }

    async def buy_item(self, vendor: int, item: int, bundles: int = 1) -> dict:
        """Buy an item from the last observed catalogue. Count is in vendor bundles."""
        async with self._actions:
            action = "buy_item"
            _, error = self._resolve_vendor(vendor, action)
            if error is not None:
                return error
            if isinstance(bundles, bool) or not isinstance(bundles, int) or not 1 <= bundles <= 255:
                return self._failure(action, "invalid_count", count=bundles)
            if self._vendor_inventory is None or self._vendor_inventory[0] != vendor:
                return self._failure(action, "vendor_stock_not_open")
            if item not in self._vendor_inventory[1]:
                return self._failure(action, "item_not_listed", entry=item)
            if self.conn is None:
                return self._failure(action, "not_connected")

            vendor_text = guid_text(vendor)
            reply = await self._game_request(
                action,
                packets.CMSG_BUY_ITEM,
                packets.buy_item(vendor, item, bundles),
                lambda p: (
                    (p.name == "SMSG_BUY_ITEM" and p.message.guid == vendor)
                    or (
                        p.name == "SMSG_BUY_FAILED"
                        and p.message.guid in (0, vendor)
                        and p.message.item == item
                    )
                    or p.name == "SMSG_INVENTORY_CHANGE_FAILURE"
                ),
                vendor=vendor_text,
                entry=item,
                bundles=bundles,
            )
            if reply is None:
                return self._failure(action, "timeout")
            if reply.name != "SMSG_BUY_ITEM":
                return self._failure(action, reason_name(reply.message.result), entry=item)
            bought = reply.message
            purchase = {
                "vendor": vendor_text,
                "entry": item,
                "count": bought.amount_bought,
                "available": None
                if bought.amount_for_sale == 0xFFFFFFFF
                else bought.amount_for_sale,
            }
            self.journal.record(
                "item_bought", item_name=self._item_info.get(item, {}).get("name"), **purchase
            )
            return {"result": "bought", **purchase}

    async def sell_item(
        self, item: int, vendor: int | None = None, count: int | None = None
    ) -> dict:
        """Sell part or all of an observed bag item to a nearby vendor."""
        async with self._actions:
            obj = self.objects.get(item)
            if (
                obj is None
                or obj.kind not in ("item", "container")
                or self._bag_item_position(item) is None
            ):
                return self._failure("sell_item", "item_not_in_bag", item=guid_text(item))
            vendor_obj, vendor_error = self._resolve_vendor(vendor, "sell_item")
            if vendor_error is not None or vendor_obj is None:
                return vendor_error or self._failure("sell_item", "vendor_not_visible")
            stack_count = obj.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1
            if count is None:
                amount = stack_count
            elif (
                isinstance(count, bool)
                or not isinstance(count, int)
                or not 1 <= count <= stack_count
            ):
                return self._failure(
                    "sell_item",
                    "invalid_count",
                    item=guid_text(item),
                    count=count,
                )
            else:
                amount = count
            if self.conn is None:
                return self._failure("sell_item", "not_connected", item=guid_text(item))

            item_text = guid_text(item)
            vendor_text = guid_text(vendor_obj.guid)
            me_before = self.me
            money_before = (
                int(me_before.fields.get(int(F.PLAYER_FIELD_COINAGE), 0))
                if me_before is not None
                else 0
            )
            response: dict[str, int | str] = {}

            def observe(event: dict) -> None:
                if event.get("kind") == "sell_item_result" and (
                    event.get("item") == item_text or event.get("vendor") == vendor_text
                ):
                    response["result"] = int(event.get("result") or 0)
                    response["reason"] = str(event.get("reason") or "")

            unsubscribe = self.journal.subscribe(observe)
            try:
                self.journal.record(
                    "action_sent",
                    action="sell_item",
                    vendor=vendor_text,
                    item=item_text,
                    count=amount,
                )
                self.conn.send(
                    packets.CMSG_SELL_ITEM,
                    packets.sell_item(int(vendor_obj.guid), int(item), amount),
                )
                await self.conn.drain()
                deadline = time.monotonic() + 3.0
                sold = False
                money_after = money_before
                while time.monotonic() < deadline:
                    if response and response.get("result") != 0:
                        return self._failure(
                            "sell_item",
                            str(response.get("reason") or "sell_failed"),
                            vendor=vendor_text,
                            item=item_text,
                            server_result=response.get("result"),
                        )
                    current = self.objects.get(item)
                    current_count = (
                        (current.fields.get(int(F.ITEM_STACK_COUNT), 0) or 1)
                        if current is not None
                        else 0
                    )
                    sold = current is None or current_count < stack_count
                    me_after = self.me
                    money_after = (
                        int(me_after.fields.get(int(F.PLAYER_FIELD_COINAGE), 0))
                        if me_after is not None
                        else money_before
                    )
                    if sold or money_after > money_before or response.get("result") == 0:
                        break
                    await asyncio.sleep(0.05)
                if response and response.get("result") != 0:
                    return self._failure(
                        "sell_item",
                        str(response.get("reason") or "sell_failed"),
                        vendor=vendor_text,
                        item=item_text,
                        server_result=response.get("result"),
                    )
                if not sold and money_after <= money_before and response.get("result") != 0:
                    return self._failure(
                        "sell_item",
                        "no_inventory_update",
                        vendor=vendor_text,
                        item=item_text,
                    )
                money_received = max(0, money_after - money_before)
                self.journal.record(
                    "item_sold",
                    vendor=vendor_text,
                    item=item_text,
                    entry=obj.entry,
                    item_name=self._item_info.get(obj.entry, {}).get("name"),
                    count=amount,
                    money_received=money_received,
                )
                return {
                    "result": "sold",
                    "vendor": vendor_text,
                    "item": item_text,
                    "entry": obj.entry,
                    "count": amount,
                    "money_received": money_received,
                }
            finally:
                unsubscribe()

    def _buyback_slots(self) -> dict[int, int]:
        me = self.me
        if me is None:
            return {}
        return {
            guid: index
            for index in range(BUYBACK_SLOT_COUNT)
            if (guid := self._item_field_guid(me, BUYBACK_ITEM_FIELD + index * 2))
        }

    @property
    def buyback(self) -> list[dict]:
        """Previously sold items and prices reported in this character's buyback fields."""
        me = self.me
        if me is None:
            return []
        items = []
        for guid, index in self._buyback_slots().items():
            if item := self._slot_item(guid):
                items.append(
                    {
                        **item,
                        "guid": guid_text(guid),
                        "price": me.fields.get(BUYBACK_PRICE_FIELD + index, 0),
                    }
                )
        return items

    async def buyback_item(self, item: int, vendor: int) -> dict:
        """Repurchase a sold stack by its observed buyback GUID."""
        async with self._actions:
            action = "buyback_item"
            _, error = self._resolve_vendor(vendor, action)
            if error is not None:
                return error
            index = self._buyback_slots().get(item)
            sold = self._slot_item(item)
            if index is None or sold is None:
                return self._failure(action, "item_not_in_buyback", item=guid_text(item))
            if self.conn is None:
                return self._failure(action, "not_connected")

            entry = sold["entry"]
            count = sold["count"]

            def carried_count() -> int:
                return sum(
                    stack["count"] for stack in self.carried_inventory if stack["entry"] == entry
                )

            before = carried_count()
            price = self.me.fields.get(BUYBACK_PRICE_FIELD + index, 0)

            def completed_or_failed(packet) -> bool:
                if packet.name == "SMSG_BUY_FAILED":
                    return packet.message.guid in (0, vendor) and packet.message.item in (0, entry)
                if packet.name == "SMSG_SELL_ITEM":
                    return packet.message.guid in (0, vendor) and packet.message.item == 0
                if packet.name == "SMSG_INVENTORY_CHANGE_FAILURE":
                    return True
                return item not in self._buyback_slots() and carried_count() >= before + count

            restored = await self._game_request(
                action,
                packets.CMSG_BUYBACK_ITEM,
                packets.buyback_item(vendor, FIRST_BUYBACK_SLOT + index),
                completed_or_failed,
                vendor=guid_text(vendor),
                item=guid_text(item),
            )
            if restored is None:
                return self._failure(action, "timeout", entry=entry)
            if restored.name == "SMSG_SELL_ITEM":
                return self._failure(action, restored.message.reason, entry=entry)
            if restored.name in ("SMSG_BUY_FAILED", "SMSG_INVENTORY_CHANGE_FAILURE"):
                return self._failure(action, reason_name(restored.message.result), entry=entry)
            purchase = {
                "vendor": guid_text(vendor),
                "item": guid_text(item),
                "entry": entry,
                "count": count,
                "money_spent": price,
            }
            self.journal.record(
                "item_bought_back", item_name=self._item_info.get(entry, {}).get("name"), **purchase
            )
            return {"result": "bought_back", **purchase}

    def _resolve_repair_vendor(
        self, vendor: int | None, action: str
    ) -> tuple[object | None, dict | None]:
        if self.position is None:
            return None, self._failure(action, "no_position")

        def is_repairer(obj) -> bool:
            return (
                obj.kind == "creature"
                and bool(int(obj.fields.get(int(F.UNIT_NPC_FLAGS), 0)) & UNIT_NPC_FLAG_REPAIR)
                and int(obj.fields.get(int(F.UNIT_HEALTH), 1)) > 0
            )

        if vendor is None:
            candidates = [
                obj
                for obj in self.objects.nearby(self.position, 10.0, exclude=self.guid)
                if is_repairer(obj)
            ]
            if not candidates:
                return None, self._failure(action, "repairer_not_visible")
            return candidates[0], None
        obj = self.objects.get(vendor)
        if obj is None or not is_repairer(obj):
            return None, self._failure(action, "repairer_not_visible", vendor=guid_text(vendor))
        position = obj.current_position()
        distance = self.position.distance_to(position) if position is not None else None
        if distance is None or distance > 5.0:
            return None, self._failure(
                action,
                "repairer_out_of_range",
                vendor=guid_text(vendor),
                distance_yards=round(distance, 1) if distance is not None else None,
            )
        return obj, None

    def _owned_repair_targets(self) -> list[tuple[object, dict]]:
        targets = []
        for obj in self.objects.objects.values():
            if obj.kind not in ("item", "container"):
                continue
            if self._item_position(obj.guid) is None:
                continue
            wear = _item_wear(obj)
            if wear["max_durability"] > 0:
                targets.append((obj, wear))
        return targets

    @property
    def money(self) -> int:
        me = self.me
        return int(me.fields.get(int(F.PLAYER_FIELD_COINAGE), 0)) if me is not None else 0

    async def _repair(self, vendor: int | None, item: int | None, action: str) -> dict:
        targets: list[tuple[object, dict]]
        if item is not None:
            obj = self.objects.get(item)
            if (
                obj is None
                or obj.kind not in ("item", "container")
                or self._item_position(item) is None
            ):
                return self._failure(action, "item_not_owned", item=guid_text(item))
            wear = _item_wear(obj)
            if wear["max_durability"] <= 0:
                return self._failure(
                    action,
                    "not_repairable",
                    item=guid_text(item),
                    entry=obj.entry,
                )
            if wear["durability"] >= wear["max_durability"]:
                return {
                    "result": "already_repaired",
                    "item": guid_text(item),
                    "entry": obj.entry,
                    **wear,
                }
            targets = [(obj, wear)]
        else:
            targets = [
                (obj, wear)
                for obj, wear in self._owned_repair_targets()
                if wear["durability"] < wear["max_durability"]
            ]
            if not targets:
                return {
                    "result": "nothing_to_repair",
                    "repaired": [],
                    "repaired_count": 0,
                    "remaining": [],
                    "remaining_count": 0,
                    "money_spent": 0,
                }

        vendor_obj, vendor_error = self._resolve_repair_vendor(vendor, action)
        if vendor_error is not None or vendor_obj is None:
            return vendor_error or self._failure(action, "repairer_not_visible")
        if self.conn is None:
            return self._failure(action, "not_connected")

        vendor_text = guid_text(vendor_obj.guid)
        item_text = guid_text(item) if item is not None else None
        before = {obj.guid: dict(wear) for obj, wear in targets}
        money_before = self.money
        sent = {"action": action, "vendor": vendor_text, "target_count": len(targets)}
        if item_text is not None:
            sent["item"] = item_text
        self.journal.record("action_sent", **sent)
        self.conn.send(
            packets.CMSG_REPAIR_ITEM,
            packets.repair_item(int(vendor_obj.guid), int(item) if item is not None else 0),
        )
        await self.conn.drain()

        deadline = time.monotonic() + 3.0
        last_state = None
        last_change_at = None
        repaired_any = False
        while time.monotonic() < deadline:
            state = {}
            for guid, wear in before.items():
                current = self.objects.get(guid)
                state[guid] = _item_wear(current) if current is not None else dict(wear)
            signature = tuple((guid, wear["durability"]) for guid, wear in sorted(state.items()))
            if signature != last_state:
                last_state = signature
                if any(
                    state[guid]["durability"] > wear["durability"] for guid, wear in before.items()
                ):
                    repaired_any = True
                    last_change_at = time.monotonic()
            if (self.money != money_before or money_before == 0) and all(
                state[guid]["durability"] >= wear["max_durability"] for guid, wear in before.items()
            ):
                break
            if (
                repaired_any
                and last_change_at is not None
                and time.monotonic() - last_change_at >= 0.25
            ):
                break
            await asyncio.sleep(0.05)

        money_after = self.money
        money_spent = max(0, money_before - money_after)
        repaired = []
        remaining = []
        for obj, wear_before in targets:
            current = self.objects.get(obj.guid)
            wear = _item_wear(current) if current is not None else dict(wear_before)
            entry = {
                "item": guid_text(obj.guid),
                "entry": obj.entry,
                **wear,
            }
            if wear["durability"] > wear_before["durability"]:
                repaired.append(entry)
            if wear["durability"] < wear["max_durability"]:
                remaining.append(entry)

        if not repaired:
            failure = self._failure(
                action,
                "no_repair_update",
                vendor=vendor_text,
                remaining_count=len(remaining),
                money=money_after,
            )
            if item_text is not None:
                failure["item"] = item_text
            return failure

        result = "repaired" if not remaining else "partial"
        self.journal.record(
            "items_repaired",
            vendor=vendor_text,
            item=item_text,
            repaired_count=len(repaired),
            remaining_count=len(remaining),
            money_spent=money_spent,
        )
        data = {
            "result": result,
            "vendor": vendor_text,
            "money_spent": money_spent,
            "repaired": repaired[:20],
            "repaired_count": len(repaired),
            "remaining": remaining[:20],
            "remaining_count": len(remaining),
        }
        if item_text is not None:
            final = next(
                (entry for entry in repaired if entry["item"] == item_text),
                repaired[0],
            )
            data.update(final)
        return data

    async def repair_items(self, vendor: int | None = None) -> dict:
        """Repair all damaged owned items at a nearby repair-capable NPC."""
        async with self._actions:
            return await self._repair(vendor, None, "repair_items")

    async def repair_item(self, item: int, vendor: int | None = None) -> dict:
        """Repair one owned item at a nearby repair-capable NPC."""
        async with self._actions:
            return await self._repair(vendor, item, "repair_item")
