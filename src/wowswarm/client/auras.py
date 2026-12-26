"""Vanilla auras from visible unit update fields and owner-only duration packets."""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, replace

from wowswarm.client.gameplay import guid_text
from wowswarm.client.objects import F, WorldObject
from wowswarm.client.spells import load_spell_catalog

AURA_SLOTS = 48
HELPFUL_SLOTS = 32
CANCELABLE_FLAG = 0x1
CMSG_CANCEL_AURA = 0x0136
# The immediate slot-duration message can precede the next object update.
DURATION_PAIR_SECONDS = 2.0
AURA_FIELDS = range(F.UNIT_AURA, F.UNIT_AURASTATE)


@dataclass(frozen=True, slots=True)
class Aura:
    slot: int
    spell: int
    applications: int
    flags: int
    expires_at: float | None = None

    @property
    def helpful(self) -> bool:
        return self.slot < HELPFUL_SLOTS

    @property
    def cancelable(self) -> bool:
        return self.helpful and bool(self.flags & CANCELABLE_FLAG)

    def describe(self, now: float, name: str | None, stacks: int | None) -> dict:
        return {
            "slot": self.slot,
            "spell": self.spell,
            "name": name,
            "helpful": self.helpful,
            "cancelable": self.cancelable,
            # The client's application count may also include proc charges.
            "applications": self.applications,
            "stacks": stacks,
            "remaining_ms": (
                None if self.expires_at is None else max(0, round((self.expires_at - now) * 1000))
            ),
        }


class AuraMixin:
    def _reset_aura_observations(self) -> None:
        self._auras: dict[int, dict[int, Aura]] = {}
        self._aura_timers: dict[int, tuple[float, float]] = {}

    def _describe_aura(self, aura: Aura, now: float) -> dict:
        spell = load_spell_catalog(self.settings.data_dir).get(aura.spell)
        stacks = None
        if spell is not None:
            if spell.stack_limit <= 1:
                stacks = 1
            elif not spell.proc_charges:
                stacks = aura.applications
        return aura.describe(now, spell.name if spell else None, stacks)

    def auras(self, guid: int | None = None) -> list[dict]:
        guid = self.guid if guid is None else guid
        if guid is None or not self._visible_unit(guid):
            return []
        now = time.monotonic()
        return [self._describe_aura(aura, now) for aura in self._auras.get(guid, {}).values()]

    def _aura_event(self, kind: str, guid: int, aura: Aura, now: float) -> None:
        self.journal.record(
            kind, guid=guid_text(guid), spell=aura.spell, aura=self._describe_aura(aura, now)
        )

    def _observe_auras(self, obj: WorldObject, *, created: bool = False) -> None:
        previous = self._auras.get(obj.guid, {})
        current = {}
        now = time.monotonic()
        timers = self._aura_timers if obj.guid == self.guid else {}
        first_slot = 0 if self.perception.show_buffs(obj) else HELPFUL_SLOTS
        for slot in range(first_slot, AURA_SLOTS):
            spell = obj.fields.get(F.UNIT_AURA + slot, 0)
            old = previous.get(slot)
            if old is not None and old.spell != spell:
                self._aura_event("aura_removed", obj.guid, old, now)
            if not spell:
                if old is not None:
                    timers.pop(slot, None)
                continue
            expiry = old.expires_at if old is not None and old.spell == spell else None
            if pending := timers.pop(slot, None):
                observed_at, expires_at = pending
                if now - observed_at <= DURATION_PAIR_SECONDS:
                    expiry = expires_at
            flags = (obj.fields.get(F.UNIT_AURAFLAGS + slot // 8, 0) >> (4 * (slot % 8))) & 0xF
            count = (
                obj.fields.get(F.UNIT_AURAAPPLICATIONS + slot // 4, 0) >> (8 * (slot % 4))
            ) & 0xFF
            aura = Aura(slot, spell, count + 1, flags, expiry)
            current[slot] = aura
            if old is None or old.spell != spell:
                self._aura_event(
                    "aura_observed" if created else "aura_applied", obj.guid, aura, now
                )
            elif old != aura:
                self._aura_event("aura_changed", obj.guid, aura, now)
        self._auras[obj.guid] = current

    def _on_SMSG_UPDATE_AURA_DURATION(self, message) -> None:
        slot = message.aura_slot
        if self.guid is None or not 0 <= slot < AURA_SLOTS:
            return
        now = time.monotonic()
        expiry = now + message.aura_duration / 1000
        self._aura_timers[slot] = (now, expiry)
        own = self._auras.get(self.guid, {})
        if aura := own.get(slot):
            updated = replace(aura, expires_at=expiry)
            own[slot] = updated
            self._aura_event("aura_refreshed", self.guid, updated, now)

    async def cancel_aura(self, spell: int) -> dict:
        async with self._actions:
            matching = [
                aura for aura in self._auras.get(self.guid, {}).values() if aura.spell == spell
            ]
            if not matching:
                return self._failure("cancel_aura", "not_active", spell=spell)
            if not any(aura.cancelable for aura in matching):
                return self._failure("cancel_aura", "not_cancelable", spell=spell)
            if self.conn is None:
                return self._failure("cancel_aura", "not_connected", spell=spell)
            self.conn.send(CMSG_CANCEL_AURA, struct.pack("<I", spell))
            self.journal.record("action_sent", action="cancel_aura", spell=spell)
            await self.conn.drain()
            if not await self.wait_until(
                lambda: not any(aura["spell"] == spell for aura in self.auras())
            ):
                return self._failure("cancel_aura", "timeout", spell=spell)
            return {"result": "removed", "spell": spell}
