import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.quest_baseline import decision
from wowswarm.evaluation.quest_skills import QuestSkills


def position(x, y=0.0):
    return {"x": x, "y": y, "z": 0.0}


def test_fight_keeps_the_selected_target_with_multiple_attackers_and_low_health():
    enemies = [
        {
            "name": name,
            "guid": guid,
            "type": "creature",
            "alive": True,
            "distance": 3,
            "target": "01",
        }
        for name, guid in (("Wolf", "02"), ("Spider", "03"))
    ]
    snapshot = {
        "character": {
            "guid": "01",
            "alive": True,
            "in_combat": True,
            "health": 30,
            "max_health": 100,
        },
        "nearby": enemies,
        "spellbook": [],
    }
    actions = []

    async def action(name, guid):
        actions.append((name, guid))
        return {"result": "target_died"} if name == "attack" else {"result": "faced"}

    ctx = SimpleNamespace(
        inputs={"target": "Wolf"},
        snapshot=lambda **_: snapshot,
        action=action,
    )
    result = asyncio.run(QuestSkills({}).fight(ctx))
    assert result.reason == "defeated Wolf"
    assert actions == [("face", 2), ("attack", 2)]


@pytest.mark.parametrize("spell", ["Attack", 6603, "6603"])
def test_explicit_attack_stays_in_basic_melee(spell):
    enemy = {"name": "Wolf", "guid": "02", "type": "creature", "alive": True, "distance": 3}
    snapshot = {
        "character": {"guid": "01", "alive": True, "health": 30, "max_health": 60},
        "nearby": [enemy],
        "spellbook": [
            {"id": 6603, "name": "Attack", "ready": True},
            {
                "id": 133,
                "name": "Fireball",
                "ready": True,
                "direct_damage": True,
                "max_range_yards": 30,
                "min_range_yards": 0,
            },
        ],
    }
    actions = []

    def observe(**_kwargs):
        if actions.count(("face", 2)) == 3:
            enemy["alive"] = False
        return snapshot

    async def action(name, guid):
        assert name in {"face", "attack"}
        actions.append((name, guid))
        return {"result": "started" if name == "attack" else "faced"}

    ctx = SimpleNamespace(
        inputs={"target": "Wolf", "spell": spell},
        snapshot=observe,
        action=action,
    )
    result = asyncio.run(QuestSkills({}).fight(ctx))
    assert result.status == "done" and result.reason == "defeated Wolf"
    assert actions.count(("attack", 2)) == 1


@pytest.mark.parametrize("died", [True, False])
def test_late_projectile_kill_is_verified_after_bad_targets(died):
    enemy = {"name": "Wolf", "guid": "0x02", "type": "creature", "alive": True, "distance": 12}
    snapshot = {
        "character": {"guid": "01", "alive": True, "health": 30, "max_health": 60},
        "nearby": [enemy],
        "spellbook": [
            {
                "id": 133,
                "direct_damage": True,
                "max_range_yards": 30,
                "min_range_yards": 0,
                "ready": True,
            }
        ],
    }

    async def action(name, *args):
        if name == "cast":
            enemy["alive"] = not died
            return {"result": "failed", "reason": "bad_targets"}
        return {"result": "sent"}

    ctx = SimpleNamespace(inputs={"target": "Wolf"}, snapshot=lambda **_: snapshot, action=action)
    result = asyncio.run(QuestSkills({}).fight(ctx))
    assert (result.status == "done") is died


def test_fight_self_heals_and_stops_retrying_a_rejected_weapon_spell():
    async def scenario():
        enemy = {
            "name": "Wolf",
            "guid": "02",
            "type": "creature",
            "alive": True,
            "distance": 3,
            "position": position(3),
        }
        character = {"guid": "01", "alive": True, "health": 50, "max_health": 100}
        snapshot = {
            "character": character,
            "nearby": [enemy],
            "spellbook": [{"id": 100, "ready": True}, {"id": 200, "ready": True}],
        }
        casts = []
        faces = 0

        async def action(name, *args):
            nonlocal faces
            if name == "attack":
                return {"result": "started"}
            if name == "face":
                faces += 1
                if faces == 4:
                    enemy["alive"] = False
                return {"result": "faced"}
            assert name == "cast"
            casts.append(args)
            if args == (200,):
                character["health"] = 90
                return {"result": "launched"}
            return {"result": "failed", "reason": "equipped_item_class_mainhand"}

        ctx = SimpleNamespace(
            inputs={"target": "Wolf", "spell": 100, "heal": 200},
            snapshot=lambda **_: snapshot,
            action=action,
        )
        result = await QuestSkills({}).fight(ctx)
        assert result.status == "done"
        assert casts == [(200,), (100, 2)]

    asyncio.run(scenario())


def test_fight_casts_arcane_explosion_without_an_enemy_unit_target():
    async def scenario():
        enemy = {"name": "Wolf", "guid": "02", "alive": True, "distance": 3, "type": "creature"}
        snapshot = {
            "character": {"guid": "01", "alive": True, "health": 100, "max_health": 100},
            "nearby": [enemy],
            "spellbook": [
                {"id": 1449, "name": "Arcane Explosion", "ready": True, "around_caster": True}
            ],
        }

        async def action(name, *args):
            if name in {"attack", "face"}:
                return {"result": "started"}
            assert name == "cast" and args == (1449, None)
            enemy["alive"] = False
            return {"result": "launched"}

        ctx = SimpleNamespace(
            inputs={"target": "Wolf", "spell": "Arcane Explosion"},
            snapshot=lambda **_: snapshot,
            action=action,
        )
        assert (await QuestSkills({}).fight(ctx)).status == "done"

    asyncio.run(scenario())


def test_retreat_rechecks_combat_and_tries_a_shorter_path_when_the_long_leg_is_blocked():
    async def scenario():
        character = {"guid": "01", "alive": True, "in_combat": True, "position": position(0)}
        attacker = {
            "target": "01",
            "guid": "02",
            "type": "creature",
            "alive": True,
            "position": position(5),
        }
        snapshot = {"character": character, "nearby": [attacker]}
        commands = []

        async def action(name, *args, **kwargs):
            commands.append((name, args))
            if name == "stop_attack":
                return {"result": "stopped"}
            if len(commands) == 2:
                return {"result": "no_path"}
            assert kwargs["max_yards"] == 45.0
            character.update(in_combat=False, position=position(args[0], args[1]))
            snapshot["nearby"] = []
            return {"result": "arrived"}

        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action)
        assert (await QuestSkills({}).retreat(ctx)).status == "done"
        assert [name for name, _ in commands] == ["stop_attack", "move_to", "move_to"]
        assert commands[1][1][0] == pytest.approx(-45.0)
        assert commands[2][1][0] == pytest.approx(-20.0)

    asyncio.run(scenario())


def test_rest_uses_only_the_selected_item_and_yields_when_attacked():
    async def scenario():
        character = {"guid": "01", "alive": True, "health": 40, "max_health": 100}
        snapshot = {
            "character": character,
            "nearby": [],
            "inventory": [{"entry": 7, "guid": "07"}, {"entry": 8, "guid": "08"}],
        }
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            character["in_combat"] = True
            return {"result": "launched"}

        ctx = SimpleNamespace(inputs={"item": 8}, snapshot=lambda **_: snapshot, action=action)
        result = await QuestSkills({}).rest(ctx)
        assert result.reason == "combat interrupted rest"
        assert calls == [("use_item", (8,))]

    asyncio.run(scenario())


def test_equip_uses_the_requested_item_and_slot():
    async def scenario():
        commands = []

        async def action(name, *args):
            commands.append((name, args))
            return {"result": "equipped"}

        snapshot = {
            "inventory": [
                {"entry": 100, "guid": "01"},
                {"entry": 200, "guid": "02"},
                {"entry": 200, "guid": "03", "name": "Training Sword"},
            ],
            "equipment": [{"entry": 200, "guid": "02"}],
        }
        ctx = SimpleNamespace(
            inputs={"item": "Training Sword", "slot": "main_hand"},
            snapshot=lambda: snapshot,
            action=action,
        )
        assert (await QuestSkills({}).equip(ctx)).status == "done"
        assert commands == [("equip_item", (3, 15))]

    asyncio.run(scenario())


def test_repair_prioritizes_weapons_and_reports_partial_work_without_selling_items():
    async def scenario():
        vendor = {
            "name": "Smith",
            "guid": "04",
            "type": "creature",
            "alive": True,
            "can_repair": True,
            "distance": 3,
        }
        equipment = [
            {"guid": "01", "slot_name": "chest", "durability": 0, "max_durability": 10},
            {"guid": "02", "slot_name": "main_hand", "durability": 0, "max_durability": 10},
        ]
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if args == (2, 4):
                return {"result": "repaired", "money_spent": 8}
            return {"result": "failed", "reason": "no_repair_update"}

        ctx = SimpleNamespace(
            inputs={"target": "Smith"},
            snapshot=lambda **_: {"nearby": [vendor], "equipment": equipment},
            action=action,
        )
        result = await QuestSkills({}).repair(ctx)
        assert result.status == "progress"
        assert "8 copper" in result.reason
        assert "no_repair_update" in result.reason
        assert calls == [("repair_item", (2, 4)), ("repair_item", (1, 4))]
        calls.clear()
        ctx.inputs["slot"] = 1
        assert (await QuestSkills({}).repair(ctx)).status == "done"
        assert calls == [("repair_item", (2, 4))]

    asyncio.run(scenario())


def test_combat_and_service_actions_accept_explicit_inputs():
    cast = decision('{"action":"cast","spell":2050}')
    assert cast.skill.name == "cast"
    assert cast.inputs == {"spell": 2050}
    repair = decision('{"action":"repair","target":"Smith","slot":15}')
    assert repair.skill.name == "repair"
    assert repair.inputs == {"target": "Smith", "slot": 15}
    retreat = decision('{"action":"retreat"}')
    assert retreat.skill.name == "retreat"
    assert retreat.inputs == {}


def test_rest_selects_drink_even_at_full_health_and_tracks_last_item():
    async def scenario():
        character = dict(guid="01", alive=True, health=100, max_health=100, mana=2, max_mana=50)
        snapshot = dict(
            character=character,
            nearby=[],
            inventory=[
                dict(entry=7, guid="07", name="Water"),
                dict(entry=8, guid="08", name="Juice"),
            ],
            consumables=[dict(entry=7, effect="Drink"), dict(entry=8, effect="Drink")],
        )
        calls = []

        async def action(name, guid):
            calls.append((name, guid))
            snapshot["inventory"].pop()
            snapshot["consumables"].pop()
            character["mana"] = 50
            return {"result": "launched"}

        ctx = SimpleNamespace(
            inputs={"item": "Juice"}, snapshot=lambda **_: snapshot, action=action
        )
        result = await QuestSkills({}).rest(ctx)
        assert result.status == "done" and "50/50 mana" in result.reason
        ctx.inputs["item"] = "Water"
        character["health"] = 20
        assert (await QuestSkills({}).rest(ctx)).status == "done"
        assert calls == [("use_item", 8)]

    asyncio.run(scenario())


def test_fire_interrupts_rest_even_without_attackers():
    state = dict(
        character=dict(guid="01", alive=True, map_id=1, health=24, max_health=100), nearby=[]
    )
    hit = dict(target="01", map_id=1, damage_type="fire", damage=12, age_seconds=0.1)
    observations = iter([state, dict(state, environmental_damage=hit)])
    ctx = SimpleNamespace(inputs={}, snapshot=lambda **_: next(observations))
    result = asyncio.run(QuestSkills({}).rest(ctx))
    assert result.status == "needs_replan"
    assert "fire" in result.reason
