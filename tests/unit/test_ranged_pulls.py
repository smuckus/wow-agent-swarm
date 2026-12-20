import asyncio
import struct
from types import SimpleNamespace

import pytest

from wowswarm.client.spells import describe_spells
from wowswarm.evaluation.quest_skills import QuestSkills


def test_spell_range_metadata_joins_vanilla_dbc_records(tmp_path, monkeypatch):
    path = tmp_path / "Spell.dbc"
    monkeypatch.setenv("WOWSWARM_SPELL_DBC", str(path))
    spell = [0] * 139
    spell[0], spell[36], spell[61], spell[120] = 133, 35, 2, 1
    names = b"\0Fireball\0"
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", 1, 139, 139 * 4, len(names))
        + struct.pack("<139I", *spell)
        + names
    )
    ranges = path.with_name("SpellRange.dbc")
    ranges.write_bytes(
        struct.pack("<4s4I", b"WDBC", 1, 22, 22 * 4, 1)
        + struct.pack("<Iff19I", 35, 0.0, 35.0, *(0,) * 19)
        + b"\0"
    )

    known, unknown = describe_spells([133, 999])
    assert known["min_range_yards"] == 0
    assert known["max_range_yards"] == 35
    assert known["direct_damage"] is True
    assert "max_range_yards" not in unknown


@pytest.mark.parametrize("close_after_cast", [False, True])
def test_caster_pulls_at_range_and_only_starts_melee_when_target_closes(close_after_cast):
    async def scenario():
        actions = []
        state = {"x": 0.0, "target_x": 35.0, "alive": True, "casts": 0}

        def snapshot(**_options):
            return {
                "character": {"alive": True, "position": {"x": state["x"], "y": 0.0, "z": 0.0}},
                "spellbook": [
                    {
                        "id": 2050,
                        "ready": True,
                        "direct_damage": False,
                        "min_range_yards": 0.0,
                        "max_range_yards": 40.0,
                    },
                    {
                        "id": 133,
                        "ready": True,
                        "direct_damage": True,
                        "min_range_yards": 0.0,
                        "max_range_yards": 35.0,
                    },
                ],
                "nearby": [
                    {
                        "guid": "0x02",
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

        ctx = SimpleNamespace(inputs={"target": "Wolf"}, snapshot=snapshot, action=action)
        result = await QuestSkills({}).fight(ctx)
        assert result.status == "done"
        assert [args[0] for name, args in actions if name == "move_to"] == pytest.approx([4, 8])
        assert [args for name, args in actions if name == "cast"] == [(133, 2), (133, 2)]
        assert [args for name, args in actions if name == "attack"] == (
            [(2,)] if close_after_cast else []
        )

    asyncio.run(scenario())
