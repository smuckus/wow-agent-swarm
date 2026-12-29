"""Combat and loot primitives, using only this client's server messages.

No chasing, rotation or choice of target is built in: policies will compose these
controls with movement. Actions with no server reply (face/target) return `sent`.
"""

from __future__ import annotations

import asyncio
import copy
import math
import time
from dataclasses import asdict, dataclass, replace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.objects import PLAYER_FLAGS_GHOST, UNIT_FLAG_IN_COMBAT, F, Position
from wowswarm.client.perception import interaction_blocker, slot_blocker
from wowswarm.client.spells import load_spell_catalog
from wowswarm.terrain_water import SUBMERGED_RECLAIM


def guid_text(guid: int) -> str:
    return f"0x{guid:016X}"


def reason_name(reason) -> str:
    return getattr(reason, "name", str(reason)).lower()


def _signed_word(raw: int) -> int:
    # The generated vanilla parser reads these signed fields as unsigned words.
    return raw - (1 << 32) if raw >= 1 << 31 else raw


@dataclass(frozen=True, slots=True)
class _BreathTimer:
    remaining: float
    duration: float
    scale: int
    paused: bool
    observed_at: float

    def remaining_at(self, now: float) -> float:
        elapsed = max(0.0, now - self.observed_at)
        remaining = self.remaining if self.paused else self.remaining + elapsed * self.scale
        return min(self.duration, max(0.0, remaining))

    def summary(self, now: float) -> dict:
        remaining = self.remaining_at(now)
        draining = self.scale < 0 and not self.paused
        return {
            "remaining_seconds": round(remaining, 3),
            "duration_seconds": self.duration,
            "scale": self.scale,
            "paused": self.paused,
            "seconds_to_empty": round(remaining / -self.scale, 3) if draining else None,
        }


class GameplayMixin:
    def _init_gameplay(self) -> None:
        self.spells: set[int] = set()
        self.loot_window: dict | None = None
        self.corpse: dict | None = None
        self.corpse_reclaim_ready_at = 0.0
        self._corpse_query_requested = False
        self.attacking: int | None = None
        self._active_cast: tuple[int, float] | None = None
        self._channel: tuple[int, float] | None = None
        self._actions = asyncio.Lock()
        self._reset_environment_observations()

    def _reset_gameplay_observations(self) -> None:
        self.spells.clear()
        self.loot_window = None
        self.corpse = None
        self.corpse_reclaim_ready_at = 0.0
        self._corpse_query_requested = False
        self.attacking = None
        self._active_cast = None
        self._channel = None
        self._reset_environment_observations()

    def _reset_environment_observations(self) -> None:
        self._breath_timer: _BreathTimer | None = None
        self._environmental_damage: tuple[float, dict] | None = None

    def environment_observations(self) -> dict:
        """Expose an estimated timer and the most recent own server damage receipt."""
        now = time.monotonic()
        damage = None
        if self._environmental_damage is not None:
            observed_at, fields = self._environmental_damage
            damage = {**fields, "age_seconds": round(now - observed_at, 3)}
        return {
            "breath": self._breath_timer.summary(now) if self._breath_timer else None,
            "environmental_damage": damage,
        }

    @property
    def ghost(self) -> bool:
        me = self.me
        return me is not None and bool(me.fields.get(F.PLAYER_FLAGS, 0) & PLAYER_FLAGS_GHOST)

    @property
    def dead(self) -> bool:
        me = self.me
        return me is not None and (me.fields.get(F.UNIT_HEALTH, 1) == 0 or self.ghost)

    def _visible_unit(self, guid: int) -> bool:
        obj = self.objects.get(guid)
        return obj is not None and obj.is_unit

    def _container_opening_spell(self, lock_id: int) -> int:
        if lock_id <= 0:
            return 3365
        catalog_fn = getattr(self, "_profession_catalog", None)
        catalog = catalog_fn() if callable(catalog_fn) else None
        lock = catalog.locks.get(lock_id) if catalog is not None else None
        if lock is not None:
            for case in lock.cases:
                if case.index == 13:
                    return 6478
                if case.index == 5:
                    return 3365
        return 3365

    def _failure(self, action: str, reason: str, **details) -> dict:
        self.journal.record("action_failed", action=action, reason=reason, **details)
        return {"result": "failed", "reason": reason, **details}

    async def _game_request(self, action, opcode, body, predicate, timeout=10.0, **details):
        self.journal.record("action_sent", action=action, **details)
        try:
            return await self._request(opcode, body, predicate, timeout)
        except TimeoutError:
            return None

    async def target(self, guid: int | None) -> dict:
        if guid is not None and (
            reason := self.perception.interaction_error(guid, ("creature", "player"))
        ):
            return self._failure("target", reason)
        assert self.conn is not None
        self.conn.send(packets.CMSG_SET_SELECTION, packets.guid_body(guid or 0))
        await self.conn.drain()
        self.journal.record("targeted", target=guid_text(guid or 0))
        return {"result": "sent"}

    async def stand(self) -> dict:
        async with self._actions:
            return await self._stand()

    async def _stand(self):
        if not self.me or not self.conn:
            return self._failure("stand", "not_connected")
        state = wm.UnitStandState.STAND
        reply = await self._game_request(
            "stand",
            packets.CMSG_STANDSTATECHANGE,
            state.value.to_bytes(4, "little"),
            lambda packet: (
                packet.name == "SMSG_STANDSTATE_UPDATE" and packet.message.state == state
            ),
        )
        if reply is None:
            return self._failure("stand", "timeout")
        self.journal.record("stood")
        return {"result": "stood"}

    async def face(self, guid: int) -> dict:
        if not self._visible_unit(guid):
            return self._failure("face", "not_visible")
        async with self._moving:
            obj = self.objects.get(guid)
            pos = obj.current_position() if obj else None
            if pos is None:
                return self._failure("face", "no_position")
            assert self.conn is not None and self.position is not None
            self.position.orientation = math.atan2(
                pos.y - self.position.y, pos.x - self.position.x
            ) % (2 * math.pi)
            self.conn.send(packets.MSG_MOVE_SET_FACING, self._movement(packets.MOVEFLAG_NONE))
            await self.conn.drain()
            self.journal.record("faced", target=guid_text(guid))
            return {"result": "sent"}

    async def turn(self, heading: float) -> dict:
        """Face a compass heading without requiring a visible unit target."""
        if (
            isinstance(heading, bool)
            or not isinstance(heading, (int, float))
            or not math.isfinite(float(heading))
        ):
            return self._failure("turn", "invalid_heading")
        if self.conn is None or self.position is None:
            return self._failure("turn", "not_in_world")
        async with self._moving:
            normalized = float(heading) % math.tau
            self.position.orientation = normalized
            self.conn.send(packets.MSG_MOVE_SET_FACING, self._movement(packets.MOVEFLAG_NONE))
            await self.conn.drain()
            self.journal.record("turned", heading=round(normalized, 4))
            return {"result": "turned", "heading": round(normalized, 4)}

    async def release_spirit(self) -> dict:
        async with self._actions:
            if not self.dead:
                return {"result": "alive"}
            if self.ghost:
                return {"result": "already_ghost"}
            if self.conn is None:
                return self._failure("release_spirit", "not_connected")
            self.conn.send(packets.CMSG_REPOP_REQUEST, b"")
            await self.conn.drain()
            self.journal.record("spirit_released")
            return {"result": "sent"}

    async def corpse_query(self) -> dict:
        async with self._actions:
            if self.conn is None:
                return self._failure("corpse_query", "not_connected")
            packet = await self._game_request(
                "corpse_query",
                packets.MSG_CORPSE_QUERY,
                b"",
                lambda packet: packet.name == "MSG_CORPSE_QUERY_Server",
            )
            if packet is None:
                return self._failure("corpse_query", "timeout")
            if (result := self.corpse_summary()) is None:
                return self._failure("corpse_query", "invalid_response")
            return result

    def corpse_summary(self) -> dict | None:
        """Return the server-known corpse marker with its distance from the character."""
        if self.corpse is None:
            return None
        result = copy.deepcopy(self.corpse)
        if delay := self._reclaim_delay():
            result["reclaim_in_seconds"] = delay["retry_after"]
        if (
            result.get("map") == self.map_id
            and self.position is not None
            and all(axis in result for axis in ("x", "y", "z"))
        ):
            result["distance_yards"] = round(
                self.position.distance_to(Position(result["x"], result["y"], result["z"])),
                1,
            )
        return result

    def _observe_corpse_state(self) -> None:
        """Request the corpse marker automatically when the character becomes a ghost."""
        if not self.dead:
            self._corpse_query_requested = False
            self.corpse = None
            return
        self._breath_timer = None
        if not self.ghost or self._corpse_query_requested:
            return
        if self.conn is None or self.closed.is_set():
            return
        self._corpse_query_requested = True
        self.conn.send(packets.MSG_CORPSE_QUERY, b"")
        self.journal.record("corpse_query_requested")

    def _reclaim_delay(self) -> dict | None:
        remaining = self.corpse_reclaim_ready_at - time.monotonic()
        if remaining <= 0:
            return None
        return {"result": "delayed", "retry_after": math.ceil(remaining * 10) / 10}

    async def reclaim_corpse(self) -> dict:
        async with self._actions:
            if not self.dead:
                return {"result": "alive"}
            if self.conn is None or self.guid is None:
                return self._failure("reclaim_corpse", "not_connected")
            delay = self._reclaim_delay()
            if delay is not None:
                if delay["retry_after"] > 35.0:
                    return delay
                await asyncio.sleep(delay["retry_after"] + 0.05)
                if self.me is not None and not self.dead:
                    return {"result": "alive"}
                if delay := self._reclaim_delay():
                    return delay
            if self.conn is None or self.closed.is_set():
                return self._failure("reclaim_corpse", "not_connected")
            if self.terrain_water and self.map_id is not None and self.position is not None:
                p = self.position
                if self.terrain_water.submerged(self.map_id, (p.x, p.y, p.z)):
                    return self._failure("reclaim_corpse", SUBMERGED_RECLAIM)
            self.conn.send(packets.CMSG_RECLAIM_CORPSE, packets.guid_body(self.guid))
            await self.conn.drain()
            self.journal.record("corpse_reclaim_requested")
            await self.wait_until(
                lambda: (
                    (self.me is not None and not self.dead)
                    or self.corpse_reclaim_ready_at > time.monotonic()
                ),
                timeout=5.0,
            )
            if self.me is not None and not self.dead:
                self.journal.record("resurrected", source="corpse")
                self.corpse_reclaim_ready_at = 0.0
                return {"result": "resurrected", "source": "corpse"}
            if delay := self._reclaim_delay():
                return delay
            return self._failure("reclaim_corpse", "not_resurrected")

    async def spirit_heal(self, guid: int) -> dict:
        async with self._actions:
            if not self._visible_unit(guid):
                return self._failure("spirit_heal", "not_visible")
            if not self.dead:
                return {"result": "alive"}
            if self.conn is None:
                return self._failure("spirit_heal", "not_connected")
            self.conn.send(packets.CMSG_SPIRIT_HEALER_ACTIVATE, packets.guid_body(guid))
            await self.conn.drain()
            self.journal.record("spirit_heal_requested", guid=guid)
            if await self.wait_until(
                lambda: self.me is not None and not self.dead,
                timeout=15.0,
            ):
                self.journal.record("resurrected", source="spirit_healer", guid=guid)
                self.corpse_reclaim_ready_at = 0.0
                return {"result": "resurrected", "source": "spirit_healer"}
            return self._failure("spirit_heal", "not_resurrected")

    async def attack(self, guid: int) -> dict:
        """Start autoattack. Swing errors (range/facing) arrive later in the journal."""
        async with self._actions:
            self._last_combat_action_at = time.monotonic()
            obj = self.objects.get(guid)
            if obj is None or not obj.is_unit:
                return self._failure("attack", "not_visible")
            target = guid_text(guid)
            if obj.fields.get(F.UNIT_HEALTH) == 0:
                return self._failure("attack", "target_dead", target=target)
            unit = self.observe(guid) or {}
            if blocker := combat_target_blocker(unit):
                return self._failure("attack", "non_combat_target", target=target, detail=blocker)
            if self.attacking == guid:
                return {"result": "started"}
            p = await self._game_request(
                "attack",
                packets.CMSG_ATTACKSWING,
                packets.guid_body(guid),
                lambda p: (
                    (
                        p.name == "SMSG_ATTACKSTART"
                        and p.message.attacker == self.guid
                        and p.message.victim == guid
                    )
                    or (p.name == "SMSG_ATTACKSTOP" and p.message.player == self.guid)
                    or p.name.startswith("SMSG_ATTACKSWING_")
                ),
                target=target,
            )
            if p is None:
                return self._failure("attack", "timeout", target=target)
            if p.name.startswith("SMSG_ATTACKSWING_"):
                return self._failure(
                    "attack", p.name.removeprefix("SMSG_ATTACKSWING_").lower(), target=target
                )
            if p.name == "SMSG_ATTACKSTOP":
                if obj.fields.get(F.UNIT_HEALTH) == 0:
                    return {"result": "target_died", "target": target}
                return self._failure("attack", "server_rejected", target=target)
            return {"result": "started"}

    async def stop_attack(self) -> dict:
        async with self._actions:
            p = await self._game_request(
                "stop_attack",
                packets.CMSG_ATTACKSTOP,
                b"",
                lambda p: p.name == "SMSG_ATTACKSTOP" and p.message.player == self.guid,
            )
            return {"result": "stopped"} if p else self._failure("stop_attack", "timeout")

    async def cast(self, spell: int, guid: int | None = None, timeout: float = 15.0) -> dict:
        """Wait for spell launch or rejection, not impact. None is an implicit self target.

        A timeout is an unknown outcome; it does not cancel a spell already in flight.
        Queued next-swing spells can remain queued after this call times out.
        """
        async with self._actions:
            self._last_combat_action_at = time.monotonic()
            if spell not in self.spells:
                return self._failure("cast", "not_known", spell=spell)
            if guid is not None and not self._visible_unit(guid):
                return self._failure("cast", "not_visible", spell=spell)
            if guid is not None and guid != self.guid:
                if reason := interaction_blocker(self.objects.get(guid)):
                    return self._failure("cast", reason, spell=spell)
                info = load_spell_catalog(self.settings.data_dir).get(spell)
                if info and info.targets_enemy:
                    blocker = combat_target_blocker(self.observe(guid) or {})
                    if blocker:
                        return self._failure(
                            "cast", "non_combat_target", detail=blocker, spell=spell
                        )
            p = await self._game_request(
                "cast",
                packets.CMSG_CAST_SPELL,
                packets.cast_spell(spell, guid),
                lambda p: (
                    (
                        p.name == "SMSG_CAST_RESULT"
                        and p.message.spell == spell
                        and p.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        p.name == "SMSG_SPELL_GO"
                        and p.message.caster == self.guid
                        and p.message.spell == spell
                    )
                    or (
                        p.name == "SMSG_SPELL_FAILURE"
                        and p.message.guid == self.guid
                        and p.message.spell == spell
                    )
                ),
                timeout,
                spell=spell,
                target=guid_text(guid) if guid is not None else None,
            )
            if p is None:
                return self._failure("cast", "timeout", spell=spell)
            if p.name != "SMSG_SPELL_GO":
                return {
                    "result": "failed",
                    "reason": reason_name(
                        p.message.reason if p.name == "SMSG_CAST_RESULT" else p.message.result
                    ),
                    "spell": spell,
                }
            return {"result": "launched", "spell": spell}

    async def loot(self, guid: int, *, timeout: float = 10.0) -> dict:
        """Open a visible corpse or chest's loot window. Taking items/money is explicit."""
        async with self._actions:
            # Serialize the posture change and open against the same GUID.
            # A delayed update can leave the local posture byte stale.
            me = self.me
            posture = me.fields.get(F.UNIT_BYTES_1, 0) & 0xFF if me else 0
            seated = posture not in (wm.UnitStandState.STAND.value, wm.UnitStandState.DEAD.value)
            if seated and self.objects.get(guid):
                stood = await self._stand()
                if stood["result"] != "stood":
                    return stood
            result = await self._open_loot(guid, timeout)
            if result.get("reason") == "notstanding" and not seated:
                stood = await self._stand()
                if stood["result"] != "stood":
                    return stood
                return await self._open_loot(guid, timeout)
            return result

    async def _open_loot(self, guid, timeout):
        obj = self.objects.get(guid)
        if obj is None:
            return self._failure("loot", "not_visible")
        opening_spell = None
        if obj.kind == "gameobject":
            if reason := interaction_blocker(obj):
                return self._failure("loot", reason, target=guid_text(guid))
            if obj.gameobject_type != 3:
                return self._failure(
                    "loot",
                    "not_lootable",
                    target=guid_text(guid),
                    gameobject_type=obj.gameobject_type,
                )
            info = await self._ensure_gameobject_info(obj.entry, guid)
            if self.objects.get(guid) is not obj:
                return self._failure("loot", "not_visible")
            if reason := interaction_blocker(obj):
                return self._failure("loot", reason, target=guid_text(guid))
            if info is None:
                return self._failure(
                    "loot",
                    "unknown_gameobject",
                    target=guid_text(guid),
                )
            if self._gathering_requirements(info):
                return self._failure("loot", "requires_gathering", target=guid_text(guid))
            raw_data = info.get("raw_data") or []
            lock_id = int(raw_data[0]) if raw_data else 0
            opening_spell = self._container_opening_spell(lock_id)
            opcode = packets.CMSG_CAST_SPELL
            body = packets.cast_spell_gameobject(opening_spell, guid)
        elif obj.is_unit:
            if obj.fields.get(F.UNIT_HEALTH, 0) > 0:
                return self._failure("loot", "target_alive", target=guid_text(guid))
            if not obj.describe()["lootable"]:
                return self._failure("loot", "not_lootable", target=guid_text(guid))
            opcode = packets.CMSG_LOOT
            body = packets.guid_body(guid)
        else:
            return self._failure("loot", "not_visible")
        p = await self._game_request(
            "loot",
            opcode,
            body,
            lambda p: (
                p.name in ("SMSG_LOOT_RESPONSE", "SMSG_LOOT_RELEASE_RESPONSE")
                and p.message.guid == guid
                or (
                    p.name == "SMSG_CAST_RESULT"
                    and opening_spell is not None
                    and p.message.spell == opening_spell
                    and p.message.result != wm.SimpleSpellCastResult.SUCCESS
                )
                or (
                    p.name == "SMSG_SPELL_FAILURE"
                    and opening_spell is not None
                    and p.message.guid == self.guid
                    and p.message.spell == opening_spell
                )
            ),
            timeout=timeout,
        )
        if p is None:
            return self._failure("loot", "timeout")
        if p.name == "SMSG_CAST_RESULT":
            return self._failure(
                "loot",
                reason_name(p.message.reason or p.message.result),
                target=guid_text(guid),
            )
        if p.name == "SMSG_SPELL_FAILURE":
            return self._failure(
                "loot",
                reason_name(p.message.result),
                target=guid_text(guid),
            )
        if p.name == "SMSG_LOOT_RELEASE_RESPONSE":
            return self._failure("loot", "server_released")
        if p.message.loot_error is not None:
            return {"result": "failed", "reason": self._loot_reason(p.message.loot_error)}
        window = self.loot_window or {"guid": guid, "gold": 0, "items": []}
        return {
            "result": "opened",
            **window,
            "items": [dict(i) for i in window["items"]],
        }

    async def loot_item(self, slot: int, *, expected_window: dict | None = None) -> dict:
        async with self._actions:
            if expected_window is not None and self.loot_window is not expected_window:
                return self._failure("loot_item", "loot_window_changed")
            if self.loot_window is None:
                return self._failure("loot_item", "no_loot_window")
            row = next((i for i in self.loot_window["items"] if i["slot"] == slot), None)
            if row is None:
                return self._failure("loot_item", "no_such_slot")
            if reason := slot_blocker(row.get("slot_type", 0)):
                return self._failure("loot_item", reason, slot=slot)
            p = await self._game_request(
                "loot_item",
                packets.CMSG_AUTOSTORE_LOOT_ITEM,
                bytes([slot]),
                lambda p: (
                    (p.name == "SMSG_LOOT_REMOVED" and p.message.slot == slot)
                    or p.name
                    in (
                        "SMSG_INVENTORY_CHANGE_FAILURE",
                        "SMSG_LOOT_RESPONSE",
                        "SMSG_LOOT_RELEASE_RESPONSE",
                    )
                ),
            )
            if p is None:
                return self._failure("loot_item", "timeout")
            if p.name == "SMSG_LOOT_REMOVED":
                return {"result": "stored", "slot": slot}
            return self._loot_failure_result(p, "loot_item")

    async def loot_money(self) -> dict:
        async with self._actions:
            if self.loot_window is None:
                return self._failure("loot_money", "no_loot_window")
            if not self.loot_window["gold"]:
                return {"result": "empty"}
            p = await self._game_request(
                "loot_money",
                packets.CMSG_LOOT_MONEY,
                b"",
                lambda p: (
                    p.name
                    in ("SMSG_LOOT_CLEAR_MONEY", "SMSG_LOOT_RESPONSE", "SMSG_LOOT_RELEASE_RESPONSE")
                ),
            )
            if p is None:
                return self._failure("loot_money", "timeout")
            if p.name == "SMSG_LOOT_CLEAR_MONEY":
                return {"result": "collected"}
            return self._loot_failure_result(p, "loot_money")

    async def release_loot(self) -> dict:
        async with self._actions:
            if self.loot_window is None:
                return {"result": "closed"}
            guid = self.loot_window["guid"]
            p = await self._game_request(
                "release_loot",
                packets.CMSG_LOOT_RELEASE,
                packets.guid_body(guid),
                lambda p: p.name == "SMSG_LOOT_RELEASE_RESPONSE" and p.message.guid == guid,
            )
            return {"result": "closed"} if p else self._failure("release_loot", "timeout")

    @staticmethod
    def _loot_reason(code):
        try:
            return wm.LootMethodError(code).name.lower()
        except ValueError:
            return f"loot_error_{code}"

    def _loot_failure_result(self, p, action):
        if p.name == "SMSG_INVENTORY_CHANGE_FAILURE":
            reason = reason_name(p.message.result)
        elif p.name == "SMSG_LOOT_RESPONSE" and p.message.loot_error is not None:
            reason = self._loot_reason(p.message.loot_error)
        else:
            reason = "server_released"
        return self._failure(action, reason)

    def _on_SMSG_INITIAL_SPELLS(self, m):
        self.spells = {s.spell_id for s in m.initial_spells}
        self._reset_cooldowns()
        for cooldown in getattr(m, "cooldowns", ()):
            self._record_cooldown(
                cooldown.spell_id,
                spell_ms=cooldown.cooldown,
                category=cooldown.spell_category,
                category_ms=cooldown.category_cooldown,
                source="server",
            )
        self.journal.record("spellbook", spells=sorted(self.spells))

    def _on_SMSG_LEARNED_SPELL(self, m):
        self.spells.add(m.id)
        self.journal.record("spell_learned", spell=m.id)

    def _on_SMSG_REMOVED_SPELL(self, m):
        self.spells.discard(m.spell)
        self.journal.record("spell_removed", spell=m.spell)

    def _combatants(self, attacker, target):
        """Retain exact identities even when the units disappear before a later read."""
        fields = {"attacker": guid_text(attacker), "target": guid_text(target)}
        for role, guid in (("attacker", attacker), ("target", target)):
            # An attack on us may be reported before its source is in sight.
            unit = self.objects.get(guid)
            if unit and unit.is_unit and unit.name:
                fields[role + "_name"] = unit.name
        return fields

    def _on_SMSG_ATTACKSTART(self, m):
        if not self.perception.witness(m.attacker, m.victim):
            return
        if m.attacker == self.guid:
            self.attacking = m.victim
        self.journal.record("attack_started", **self._combatants(m.attacker, m.victim))

    def _on_SMSG_ATTACKSTOP(self, m):
        if not self.perception.witness(m.player, m.enemy):
            return
        if m.player == self.guid:
            self.attacking = None
        self.journal.record("attack_stopped", **self._combatants(m.player, m.enemy))

    def _on_SMSG_ATTACKERSTATEUPDATE(self, m):
        if not self.perception.witness(m.attacker, m.target):
            return
        self.journal.record(
            "melee",
            **self._combatants(m.attacker, m.target),
            damage=m.total_damage,
            hit_info=m.hit_info,
            victim_state=m.damage_state,
            blocked=m.blocked_amount,
            damages=[asdict(d) for d in m.damages],
        )

    def _on_SMSG_SPELLNONMELEEDAMAGELOG(self, m):
        if not self.perception.witness(m.attacker, m.target):
            return
        self.journal.record(
            "spell_damage",
            **self._combatants(m.attacker, m.target),
            spell=m.spell,
            damage=m.damage,
            absorbed=m.absorbed_damage,
            resisted=m.resisted,
        )

    def _on_SMSG_SPELLHEALLOG(self, m):
        if not self.perception.witness(m.caster, m.victim):
            return
        in_combat = (
            bool(self.me.fields.get(F.UNIT_FLAGS, 0) & UNIT_FLAG_IN_COMBAT)
            if self.me is not None and self.guid in (m.caster, m.victim)
            else None
        )
        self.journal.record(
            "spell_heal",
            caster=guid_text(m.caster),
            target=guid_text(m.victim),
            spell=m.id,
            amount=m.damage,
            critical=m.critical,
            **({"in_combat": in_combat} if in_combat is not None else {}),
        )

    def _on_SMSG_CAST_RESULT(self, m):
        if m.result != wm.SimpleSpellCastResult.SUCCESS:
            self._clear_active_cast(m.spell)
            self._failure("cast", reason_name(m.reason), spell=m.spell)

    def _on_SMSG_SPELL_FAILURE(self, m):
        if m.guid == self.guid:
            self._casting_spell = None
            self._clear_active_cast(m.spell)
            self._failure("cast", reason_name(m.result), spell=m.spell)

    @staticmethod
    def _timed_spell_state(state: tuple[int, float] | None) -> dict | None:
        if state is None:
            return None
        spell, deadline = state
        remaining = math.ceil((deadline - time.monotonic()) * 1000)
        return {"spell": spell, "remaining_ms": remaining} if remaining > 0 else None

    def cast_state(self) -> dict | None:
        return self._timed_spell_state(self._active_cast)

    def channel_state(self) -> dict | None:
        return self._timed_spell_state(self._channel)

    def _clear_active_cast(self, spell: int) -> None:
        if self._active_cast and self._active_cast[0] == spell:
            self._active_cast = None

    def _on_MSG_CHANNEL_START_Server(self, message) -> None:
        self._channel = (message.spell, time.monotonic() + message.duration / 1000)
        self.journal.record("channel_started", spell=message.spell, remaining_ms=message.duration)

    def _on_MSG_CHANNEL_UPDATE_Server(self, message) -> None:
        if self._channel is None:
            return
        spell, _ = self._channel
        if message.time:
            self._channel = (spell, time.monotonic() + message.time / 1000)
        else:
            self._channel = None
            self.journal.record("channel_ended", spell=spell)

    def _on_SMSG_SPELL_START(self, m):
        if not self.perception.witness(m.caster):
            return
        if m.caster == self.guid:
            self._casting_spell = m.spell
            if m.timer > 0:
                self._active_cast = (m.spell, time.monotonic() + m.timer / 1000)
            self._estimated_cooldown(m.spell, global_only=True)
        self.journal.record("cast_started", caster=guid_text(m.caster), spell=m.spell, ms=m.timer)

    def _on_SMSG_SPELL_GO(self, m):
        if m.caster == self.guid:
            self._clear_active_cast(m.spell)
            self._estimated_cooldown(
                m.spell, getattr(m, "cast_item", 0), update_global=self._casting_spell != m.spell
            )
            self._casting_spell = None
        elif (
            not self.perception.witness(m.caster)
            and self.guid not in m.hits
            and not any(x.target == self.guid for x in m.misses)
        ):
            return
        self.journal.record(
            "spell_launched",
            caster=guid_text(m.caster),
            spell=m.spell,
            hits=[guid_text(g) for g in m.hits if self.perception.witness(m.caster, g)],
            misses=[
                {"target": guid_text(x.target), "reason": reason_name(x.miss_info)}
                for x in m.misses
                if self.perception.witness(m.caster, x.target)
            ],
        )

    def _on_SMSG_LOOT_RESPONSE(self, m):
        if m.loot_error is not None:
            self._failure("loot", self._loot_reason(m.loot_error), target=guid_text(m.guid))
            return
        self.loot_window = {"guid": m.guid, "gold": m.gold, "items": [asdict(i) for i in m.items]}
        for row in self.loot_window["items"]:
            if reason := slot_blocker(row.get("slot_type", 0)):
                row["loot_blocked"] = reason
        for entry in {row["item"] for row in self.loot_window["items"]} - self._item_info.keys():
            self._query("item", entry, packets.CMSG_ITEM_QUERY_SINGLE, packets.item_query(entry, 0))
        obj = self.objects.get(m.guid)
        source = None
        if obj and obj.name and obj.kind in {"creature", "gameobject"}:
            source = {"name": obj.name, "entry": obj.entry, "type": obj.kind}
        self.journal.record(
            "loot_opened",
            **self.loot_window,
            **({"loot_source": source} if source else {}),
        )

    def _on_SMSG_LOOT_REMOVED(self, m):
        if self.loot_window is not None:
            self.loot_window["items"] = [
                i for i in self.loot_window["items"] if i["slot"] != m.slot
            ]
        self.journal.record("loot_removed", slot=m.slot)

    def _on_SMSG_LOOT_RELEASE_RESPONSE(self, m):
        if self.loot_window is not None and self.loot_window["guid"] == m.guid:
            self.loot_window = None
        self.journal.record("loot_closed", target=guid_text(m.guid))

    def _on_SMSG_LOOT_CLEAR_MONEY(self, m):
        if self.loot_window is not None:
            self.loot_window["gold"] = 0

    def _on_SMSG_LOOT_MONEY_NOTIFY(self, m):
        self.journal.record("money_looted", copper=m.amount)

    def _on_MSG_CORPSE_QUERY_Server(self, m):
        data = {"result": reason_name(m.result)}
        if m.map is not None:
            data["map"] = int(getattr(m.map, "value", m.map))
        if m.position is not None:
            data.update(
                x=round(float(m.position.x), 2),
                y=round(float(m.position.y), 2),
                z=round(float(m.position.z), 2),
            )
        if m.corpse_map is not None:
            data["corpse_map"] = int(getattr(m.corpse_map, "value", m.corpse_map))
        self.corpse = data
        self.journal.record("corpse_query", **data)

    def _on_SMSG_CORPSE_RECLAIM_DELAY(self, m):
        self.corpse_reclaim_ready_at = time.monotonic() + max(0, m.delay) / 1000.0
        self.journal.record("corpse_reclaim_delay", delay=m.delay)

    def _on_SMSG_START_MIRROR_TIMER(self, m):
        if m.timer != wm.TimerType.BREATH:
            return
        now = time.monotonic()
        self._breath_timer = _BreathTimer(
            m.time_remaining / 1000, m.duration / 1000, _signed_word(m.scale), m.is_frozen, now
        )
        self.journal.record("breath_started", **self._breath_timer.summary(now))

    def _on_SMSG_PAUSE_MIRROR_TIMER(self, m):
        if m.timer != wm.TimerType.BREATH or self._breath_timer is None:
            return
        now = time.monotonic()
        self._breath_timer = replace(
            self._breath_timer,
            remaining=self._breath_timer.remaining_at(now),
            paused=m.is_frozen,
            observed_at=now,
        )
        kind = "breath_paused" if m.is_frozen else "breath_resumed"
        self.journal.record(kind, **self._breath_timer.summary(now))

    def _on_SMSG_STOP_MIRROR_TIMER(self, m):
        if m.timer == wm.TimerType.BREATH:
            self._breath_timer = None
            self.journal.record("breath_stopped")

    def _on_SMSG_ENVIRONMENTAL_DAMAGE_LOG(self, m):
        if not self.perception.witness(m.guid):
            return
        fields = {
            "target": guid_text(m.guid),
            "damage_type": reason_name(m.damage_type),
            "damage": m.damage,
            "absorbed": m.absorb,
            "resisted": _signed_word(m.resist),
        }
        event = self.journal.record("environmental_damage", **fields)
        if m.guid == self.guid:
            self._environmental_damage = (
                time.monotonic(),
                {
                    **fields,
                    "sequence": event["sequence"],
                    "map_id": self.map_id,
                    "position": self.position.rounded() if self.position else None,
                },
            )

    def _on_SMSG_SPIRIT_HEALER_CONFIRM(self, m):
        self.journal.record("spirit_healer_confirm", guid=m.guid)

    def _on_SMSG_RESURRECT_REQUEST(self, m):
        self.journal.record("resurrect_request", guid=m.guid, name=m.name, player=m.player)

    def _on_SMSG_ITEM_PUSH_RESULT(self, m):
        if m.guid == self.guid:
            self.journal.record(
                "item_received", item=m.item, count=m.item_count, bag=m.bag_slot, slot=m.item_slot
            )

    def _on_SMSG_INVENTORY_CHANGE_FAILURE(self, m):
        self._failure("inventory", reason_name(m.result))
