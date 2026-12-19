"""Cooldown timers from server messages and the client's static spell and item rules."""

from __future__ import annotations

import time
from dataclasses import dataclass

from wowswarm.client.spells import load_spell_catalog


@dataclass(frozen=True, slots=True)
class Cooldown:
    deadline: float
    source: str


class CooldownMixin:
    def _reset_cooldowns(self) -> None:
        self._spell_cooldowns: dict[int, Cooldown] = {}
        self._category_cooldowns: dict[int, tuple[int, Cooldown]] = {}
        self._global_cooldowns: dict[int, Cooldown] = {}
        self._casting_spell: int | None = None

    def _record_cooldown(
        self,
        spell: int,
        *,
        spell_ms: int = 0,
        category: int = 0,
        category_ms: int = 0,
        global_category: int = 0,
        global_ms: int = 0,
        source: str,
    ) -> None:
        if max(spell_ms, category_ms, global_ms) <= 0:
            return
        now = time.monotonic()
        if spell_ms > 0:
            previous = self._spell_cooldowns.get(spell)
            if (
                source == "server"
                or not previous
                or previous.source != "server"
                or previous.deadline <= now
            ):
                self._spell_cooldowns[spell] = Cooldown(now + spell_ms / 1000, source)
        if category and category_ms > 0:
            self._category_cooldowns[category] = (spell, Cooldown(now + category_ms / 1000, source))
        if global_category and global_ms > 0:
            self._global_cooldowns[global_category] = Cooldown(now + global_ms / 1000, source)
        self.journal.record(
            "cooldown_started",
            spell=spell,
            spell_ms=spell_ms,
            category=category,
            category_ms=category_ms,
            global_ms=global_ms,
            source=source,
        )

    def _estimated_cooldown(
        self,
        spell: int,
        cast_item: int = 0,
        *,
        global_only: bool = False,
        update_global: bool = True,
    ) -> None:
        info = load_spell_catalog(self.settings.data_dir).get(spell)
        if info is None:
            return
        item = self.objects.get(cast_item) if cast_item else None
        item_effect = (
            next(
                (
                    effect
                    for effect in self._item_info.get(item.entry, {}).get("item_spells", ())
                    if effect[0] == spell
                ),
                None,
            )
            if item is not None
            else None
        )
        spell_ms, category, category_ms = info.recovery_ms, info.category, info.category_recovery_ms
        if item_effect is not None:
            _, _, _, item_ms, item_category, item_category_ms = item_effect
            spell_ms = item_ms if item_ms >= 0 else spell_ms
            category = item_category or category
            category_ms = item_category_ms if item_category_ms >= 0 else category_ms

        self._record_cooldown(
            spell,
            spell_ms=0 if global_only else spell_ms,
            category=category,
            category_ms=0 if global_only else category_ms,
            global_category=info.global_category,
            global_ms=info.global_recovery_ms if update_global else 0,
            source="client_rules",
        )

    def cooldown(
        self, spell: int, *, include_global: bool = True, category: int | None = None
    ) -> dict:
        info = load_spell_catalog(self.settings.data_dir).get(spell)
        applied = []
        if timer := self._spell_cooldowns.get(spell):
            applied.append(timer)
        category_timer = self._category_cooldowns.get(category or (info.category if info else 0))
        if category_timer:
            applied.append(category_timer[1])
        if (
            include_global
            and info is not None
            and (timer := self._global_cooldowns.get(info.global_category))
        ):
            applied.append(timer)
        now = time.monotonic()
        if applied and (timer := max(applied, key=lambda entry: entry.deadline)).deadline > now:
            return {"remaining_ms": round((timer.deadline - now) * 1000), "source": timer.source}
        return {"remaining_ms": 0, "source": None}

    def _clear_cooldown(self, spell: int) -> None:
        changed = self._spell_cooldowns.pop(spell, None) is not None
        for category, (source_spell, _) in tuple(self._category_cooldowns.items()):
            if source_spell == spell:
                del self._category_cooldowns[category]
                changed = True
        if changed:
            self.journal.record("cooldown_cleared", spell=spell)

    def _on_SMSG_SPELL_COOLDOWN(self, message) -> None:
        if message.guid != self.guid:
            return
        for entry in message.cooldowns:
            if entry.cooldown_time:
                self._record_cooldown(entry.id, spell_ms=entry.cooldown_time, source="server")
            else:
                self._estimated_cooldown(entry.id, global_only=True)

    def _on_SMSG_CLEAR_COOLDOWN(self, message) -> None:
        if message.target == self.guid:
            self._clear_cooldown(message.id)

    def _on_SMSG_COOLDOWN_EVENT(self, message) -> None:
        if message.guid == self.guid:
            self._estimated_cooldown(message.id)

    def _on_SMSG_ITEM_COOLDOWN(self, message) -> None:
        if (
            self.objects.get(message.guid) is not None
            and self._item_position(message.guid) is not None
        ):
            self._estimated_cooldown(message.id, message.guid)
