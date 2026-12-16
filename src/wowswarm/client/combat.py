"""Readers for combat messages whose HitInfo bitmask the library treats as an enum.

Keep the mask as an integer, including bits absent from the library's enum.
"""

from dataclasses import dataclass

import wow_world_messages.vanilla as wm


@dataclass
class MeleeUpdate:
    hit_info: int
    attacker: int
    target: int
    total_damage: int
    damages: list
    damage_state: int
    unknown1: int
    spell_id: int
    blocked_amount: int

    @classmethod
    async def read(cls, reader):
        hit_info = await wm.read_int(reader, 4)
        attacker = await wm.read_packed_guid(reader)
        target = await wm.read_packed_guid(reader)
        damage = await wm.read_int(reader, 4)
        count = await wm.read_int(reader, 1)
        damages = [await wm.DamageInfo.read(reader) for _ in range(count)]
        state, unknown, spell, blocked = [await wm.read_int(reader, 4) for _ in range(4)]
        return cls(hit_info, attacker, target, damage, damages, state, unknown, spell, blocked)


@dataclass
class SpellDamage:
    target: int
    attacker: int
    spell: int
    damage: int
    school: int
    absorbed_damage: int
    resisted: int
    periodic_log: int
    unused: int
    blocked: int
    hit_info: int
    extend_flag: int

    @classmethod
    async def read(cls, reader):
        target = await wm.read_packed_guid(reader)
        attacker = await wm.read_packed_guid(reader)
        sizes = [4, 4, 1, 4, 4, 1, 1, 4, 4, 1]
        values = [await wm.read_int(reader, size) for size in sizes]
        return cls(target, attacker, *values)


@dataclass
class CastResult:
    spell: int
    result: wm.SimpleSpellCastResult
    reason: wm.CastFailureReason | None
    details: bytes = b""

    @classmethod
    async def read(cls, reader):
        spell = await wm.read_int(reader, 4)
        result = wm.SimpleSpellCastResult(await wm.read_int(reader, 1))
        reason = None
        if result == wm.SimpleSpellCastResult.FAILURE:
            reason = wm.CastFailureReason(await wm.read_int(reader, 1))
        details = await reader.read()
        return cls(spell, result, reason, details)
