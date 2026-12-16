"""Inventory observations and item-use controls.

Policies refer to an item by the GUID the client observed. The bag and slot sent
to the server are derived from this client's player and container update fields,
never accepted from the policy.
"""

from __future__ import annotations

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import F

MAIN_BAG = 255
PLAYER_INVENTORY_FIELD = int(F.PLAYER_FIELD_INV_HEAD)  # GUID pairs through slot 38
INVENTORY_SLOTS = 39
BAG_SLOTS = range(19, 23)
CONTAINER_NUM_SLOTS = int(F.CONTAINER_NUM_SLOTS)
CONTAINER_FIRST_SLOT = int(F.CONTAINER_SLOT_1)
MAX_BAG_SLOTS = 64
MAX_ITEM_SPELL_SLOTS = 5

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


class ItemMixin:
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
