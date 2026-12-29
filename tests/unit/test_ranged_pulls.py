import asyncio
import struct
from types import SimpleNamespace

import pytest

from wowswarm.client.spells import describe_spells, read_spell_catalog
from wowswarm.evaluation.quest_skills import QuestSkills


def test_spell_range_metadata_joins_vanilla_dbc_records(tmp_path, monkeypatch):
    path = tmp_path / "Spell.dbc"
    monkeypatch.setenv("WOWSWARM_SPELL_DBC", str(path))
    spell = [0] * 139
    spell[0], spell[36], spell[61], spell[120] = 133, 35, 2, 1
    spell[18], spell[64], spell[76], spell[82] = 7, 5, 10, 6
    explosion = [0] * 139
    explosion[0], explosion[61], explosion[82], explosion[85], explosion[120] = 1449, 2, 22, 15, 10
    explosion[88] = 8
    hearthstone = [0] * 139
    hearthstone[0], hearthstone[61:63], hearthstone[82:84] = 8690, [5, 77], [1, 1]
    hearthstone[85], hearthstone[120] = 9, 27
    names = b"\0Fireball\0Arcane Explosion\0Hearthstone\0"
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", 3, 139, 139 * 4, len(names))
        + struct.pack("<139I", *spell)
        + struct.pack("<139I", *explosion)
        + struct.pack("<139I", *hearthstone)
        + names
    )
    ranges = path.with_name("SpellRange.dbc")
    ranges.write_bytes(
        struct.pack("<4s4I", b"WDBC", 1, 22, 22 * 4, 1)
        + struct.pack("<Iff19I", 35, 0.0, 35.0, *(0,) * 19)
        + b"\0"
    )

    path.with_name("SpellCastTimes.dbc").write_bytes(
        struct.pack("<4s5Ii", b"WDBC", 1, 2, 8, 0, 7, 1250)
    )
    path.with_name("SpellRadius.dbc").write_bytes(
        struct.pack("<4s5If", b"WDBC", 1, 2, 8, 0, 8, 7.5)
    )
    catalog = read_spell_catalog(path)
    assert catalog[133].combat_target == "enemy"
    assert catalog[133].base_damage == 13
    assert catalog[133].cast_ms == 1250
    assert catalog[1449].combat_target == "area"
    assert catalog[1449].radius == 7.5
    assert not catalog[8690].combat_target
    known, unknown, aoe = describe_spells([133, 999, 1449])
    assert known["min_range_yards"] == 0
    assert known["max_range_yards"] == 35
    assert known["direct_damage"] is True
    assert "max_range_yards" not in unknown
    assert aoe["around_caster"] is True
    assert "around_caster" not in known
    assert read_spell_catalog(path)[8690].caster_only


@pytest.mark.parametrize("close_after_cast", [False, True])
def test_caster_pulls_at_range_and_only_starts_melee_when_target_closes(close_after_cast):
    async def scenario():
        actions = []
        state = {
            "x": 0.0,
            "target_x": 35.0,
            "alive": True,
            "casts": 0,
            "health": 50 if close_after_cast else 100,
        }

        def snapshot(**_options):
            return {
                "character": {
                    "alive": True,
                    "health": state["health"],
                    "max_health": 100,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "spellbook": [
                    {
                        "id": 2050,
                        "name": "Lesser Heal",
                        "ready": True,
                        "direct_damage": False,
                        "min_range_yards": 0.0,
                        "max_range_yards": 40.0,
                    },
                    {
                        "id": 133,
                        "name": "Fireball",
                        "ready": True,
                        "direct_damage": True,
                        "min_range_yards": 0.0,
                        "max_range_yards": 35.0,
                    },
                ],
                "nearby": [
                    {
                        "guid": "0x02",
                        "type": "creature",
                        "name": "Wolf",
                        "alive": state["alive"],
                        "distance": state["target_x"] - state["x"],
                        "position": {"x": state["target_x"], "y": 0.0, "z": 0.0},
                    }
                ],
            }

        async def action(name, *args):
            actions.append((name, args))
            if name == "move_to":
                state["x"] = args[0]
                return {"result": "arrived"}
            if name == "face":
                return {"result": "sent"}
            if name == "cast":
                if args == (2050,):
                    state["health"] = 100
                    return {"result": "launched"}
                state["casts"] += 1
                if state["casts"] == 1:
                    return {"result": "failed", "reason": "out_of_range"}
                if close_after_cast:
                    state["target_x"] = state["x"] + 2.0
                else:
                    state["alive"] = False
                return {"result": "launched"}
            assert name == "attack" and close_after_cast
            state["alive"] = False
            return {"result": "started"}

        inputs = (
            {"target": "Wolf", "spell": "Fireball", "heal": "Lesser Heal"}
            if close_after_cast
            else {"target": "Wolf"}
        )
        ctx = SimpleNamespace(inputs=inputs, snapshot=snapshot, action=action)
        result = await QuestSkills({}).fight(ctx)
        assert result.status == "done"
        assert [args[0] for name, args in actions if name == "move_to"] == pytest.approx([4, 8])
        expected_casts = [(133, 2), (133, 2)]
        if close_after_cast:
            expected_casts.insert(0, (2050,))
        assert [args for name, args in actions if name == "cast"] == expected_casts
        assert [args for name, args in actions if name == "attack"] == (
            [(2,)] if close_after_cast else []
        )

    asyncio.run(scenario())
