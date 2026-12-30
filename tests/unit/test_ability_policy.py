"""Regression coverage for the CPU fight selector without a game server."""

import asyncio
import math
from types import SimpleNamespace

import pytest

from wowswarm.client.spells import SpellInfo
from wowswarm.player import PlayerAPI
from wowswarm.runtime.abilities import AbilityPolicy, context, learn_returns, options
from wowswarm.runtime.prediction import OutcomeModel


def spell(sid, target="enemy", **fields):
    return SpellInfo(sid, f"Ability {sid}", "", "", False, combat_target=target, **fields)


def scene(*ids):
    me = dict(guid="0x01", alive=True, level=9, health=100, max_health=100, mana=55, max_mana=100)
    unit = dict(guid="0x02", alive=True, level=8, health=50, max_health=100, distance=12)
    snap = dict(
        journal_id="live",
        character=me,
        nearby=[unit],
        spellbook=[dict(id=i, ready=True, min_range_yards=5, max_range_yards=25) for i in ids],
    )
    return snap, unit


def test_mechanical_filter_and_bindings():
    snap, unit = scene(*range(1, 14))
    snap["character"].update(in_combat=True, auras=[dict(spell=10)])
    snap["spellbook"][1]["ready"] = False
    snap["spellbook"][2]["min_range_yards"] = 15
    snap["spellbook"][3]["max_range_yards"] = 6
    book = {
        **{i: spell(i) for i in range(1, 6)},
        6: spell(6, "friend"),
        7: spell(7, "caster"),
        8: spell(8, "area", radius=9),
        9: spell(9, out_of_combat_only=True),
        10: spell(10, "caster", form=True),
        11: spell(11, on_swing=True),
        12: spell(12, effects=(96,)),
    }
    observed = {o.spell: o.target for o in options(snap, unit, book)}
    assert observed == {1: 2, 5: 2, 6: 1, 7: None, 8: None, 10: None, 11: 2, 0: None}
    unit["distance"] = 3
    snap["spellbook"][10]["min_range_yards"] = 0
    assert {o.spell for o in options(snap, unit, book)} == {6, 7, 8, 10, 11, 0}


def test_only_usable_equipment_unlocks_weapon_ability(monkeypatch):
    client = SimpleNamespace(
        spells={1, 2},
        equipment=[None],
        settings=SimpleNamespace(data_dir=None),
        _item_info={99: {"class_and_subclass": (3 << 32) | 2}},
    )
    book = {
        1: spell(1, equipment_class=2, equipment_mask=8),
        2: spell(2, equipment_class=2, equipment_mask=4),
        3: spell(3),
    }
    monkeypatch.setattr("wowswarm.player.load_spell_catalog", lambda _: book)
    player = SimpleNamespace(_client=client)
    assert not PlayerAPI.combat_metadata(player)
    client.equipment.append(dict(entry=99, durability=5, max_durability=5))
    assert list(PlayerAPI.combat_metadata(player)) == [1]
    client.equipment[1]["durability"] = 0
    assert not PlayerAPI.combat_metadata(player)


def test_decision_context_uses_current_power_and_visible_effect():
    snap, unit = scene(11)
    snap["character"].update(power_type="rage", rage=150, max_rage=1000)
    unit.update(auras=[dict(spell=11, remaining_ms=3700)], target="0x01")
    x = context(snap, unit, None, 3, 11)
    assert x["power_fraction"] == 0.15 and x["attackers"] == 1
    assert x["active_effect"] == 1 and x["effect_left"] == 3.7


def step(cursor=0, damage=0):
    return dict(
        cursor=cursor,
        spell=1,
        action="ability:1",
        inputs={},
        max_health=100,
        result="launched",
        reason=None,
        value=0,
        observed=dict(seconds=1, damage=damage, health_change=0, power_change=0, failed=0),
    )


def test_discounted_credit_does_not_repeat_terminal_reward():
    a, b = step(), step()
    learn_returns([a, b], 1)
    assert b["observed"]["return"] == pytest.approx(math.exp(-0.2) - 0.025)
    assert a["observed"]["return"] == pytest.approx(
        0.7 * math.exp(-0.2) * b["observed"]["return"] - 0.025
    )
    learn_returns([a, b], -2)
    assert b["observed"]["return"] < a["observed"]["return"] < 0


def test_projectile_lands_during_recast_and_cancels_last_cast(tmp_path):
    snap, unit = scene(1)
    policy = AbilityPolicy(SimpleNamespace(snapshot=lambda: snap), tmp_path / "policy.json")
    steps = [step(0), step(2), step(7)]
    steps[-1].update(result="failed", reason="interrupted")
    steps[-1]["observed"]["failed"] = 1

    def launch(sequence):
        return dict(kind="spell_launched", sequence=sequence, caster=policy.owner, spell=1)

    def impact(sequence, amount, attacker=policy.owner, target=unit["guid"]):
        return dict(
            kind="spell_damage",
            sequence=sequence,
            spell=1,
            damage=amount,
            attacker=attacker,
            target=target,
        )

    policy.finish(
        steps,
        [
            launch(1),
            impact(3, 20),
            impact(4, 40, attacker="0x03"),
            impact(5, 60, target="0x04"),
            launch(6),
            impact(8, 30),
        ],
        unit["guid"],
        1,
    )
    assert [s["outcomes"]["damage"] for s in policy.memory] == [20, 30]
    assert steps[-1]["censored"]


def test_saved_experience_changes_greedy_choice_and_stays_private(tmp_path):
    snap, unit = scene(1, 2)
    player = SimpleNamespace(snapshot=lambda: snap)
    path = tmp_path / "training.json"
    policy = AbilityPolicy(player, path, seed=11)
    book = {1: spell(1, base_damage=8), 2: spell(2, base_damage=6)}
    args = (snap, unit, book, None, 0)
    opt, row = policy.choose(*args)
    assert opt.spell == 1 and not row["explored"]
    loss = step()
    loss["inputs"] = row["inputs"]
    loss["observed"]["health_change"] = -1
    policy.finish([loss], [], unit["guid"], -2)
    original = path.read_bytes()
    model = OutcomeModel()
    restored = AbilityPolicy(player, tmp_path / "eval.json", seed=11, restore=path, model=model)
    opt, row = restored.choose(*args)
    assert model.private["ability:1"] and opt.spell == 2 and not row["explored"]
    assert row["cold"] != row["greedy"]
    assert path.read_bytes() == original
    snap["character"]["guid"] = "0x03"
    with pytest.raises(ValueError, match="Incompatible"):
        AbilityPolicy(player, path)


def test_lost_target_and_same_name_replacement_do_not_train(tmp_path):
    snap, unit = scene(1)
    unit["name"] = "Test"
    other = {**unit, "guid": "0x09"}
    player = SimpleNamespace(
        snapshot=lambda: snap, combat_metadata=lambda: {1: spell(1, base_damage=10)}
    )
    seen = []
    policy = AbilityPolicy(player, tmp_path / "history.json", seed=11, on_choice=seen.append)

    async def action(key, *args):
        if key == "cast":
            assert seen[-1][0]["selected"]
            assert args == (1, 2)
            snap["nearby"] = [other]
            return dict(result="failed", reason="not_visible")
        return {}

    snap["event_sequence"] = 0
    ctx = SimpleNamespace(snapshot=lambda **kw: snap, action=action)
    result = asyncio.run(policy.fight(ctx, unit["guid"], None))
    assert seen[-1] == []
    assert result.status == "needs_replan" and policy.last
    assert not policy.memory and not policy.path.exists()


def test_telemetry_preserves_exploratory_pick_below_top_three(tmp_path):
    snap, unit = scene(1, 2, 3, 4)
    book = {i: spell(i, base_damage=i * 10) for i in range(1, 5)}
    reports = []
    policy = AbilityPolicy(
        SimpleNamespace(snapshot=lambda: snap), tmp_path / "agent", on_choice=reports.append
    )
    policy.rng = SimpleNamespace(random=lambda: 0, choices=lambda rows, weights: [rows[-1]])
    pick, _ = policy.choose(snap, unit, book, None, 0)
    (rows,) = reports
    assert [r["rank"] for r in rows] == [1, 2, 3, 5]
    assert [r["action"] for r in rows if r["selected"]] == [pick.name]
    assert rows[-1]["action"] == "approach"
    assert [r["action"] for r in rows[:3]] == ["Ability 4", "Ability 3", "Ability 2"]


def test_rare_ability_and_continuation_survive_long_repetition(tmp_path):
    from wowswarm.runtime.prediction import PRIVATE_LIMIT

    snap, unit = scene(1, 2)
    player = SimpleNamespace(snapshot=lambda: snap)
    path = tmp_path / "abilities.json"
    policy = AbilityPolicy(player, path)
    rare = dict(step(), action="ability:2", spell=2)
    policy.finish([rare], [], unit["guid"], 1)
    policy.finish([step(i) for i in range(1050)], [], unit["guid"], -1)
    restored = AbilityPolicy(player, path)
    assert len(restored.memory) == PRIVATE_LIMIT + 1
    for action in ("ability:2", "ability:1", "ability:continuation"):
        assert list(restored.model.private[action]) == list(policy.model.private[action])


def test_spell_catalog_binds_unknown_effects_before_scoring(tmp_path):
    import struct

    from wowswarm.client.spells import read_spell_catalog

    rows = []
    for sid, effect, flags in (
        (639, 77, 0),
        (633, 67, 0),
        (3, 999, 0),
        (4, 77, 0x40),
        (5, 6, 0x20),
        (6, 6, 0x80),
    ):
        row = [0] * 173
        row[0], row[6], row[61], row[82], row[120] = sid, flags, effect, 21, 1
        rows.append(struct.pack("<173I", *row))
    path = tmp_path / "Spell.dbc"
    names = b"\0Test\0"
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", len(rows), 173, 692, len(names)) + b"".join(rows) + names
    )
    catalog = read_spell_catalog(path)
    snap, unit = scene(*catalog)
    snap["character"].update(in_combat=True, health=5)
    assert catalog[639].base_heal is None
    assert {o.spell: o.target for o in options(snap, unit, catalog)} == {
        639: 1,
        633: 1,
        3: 1,
        0: None,
    }


def test_item_activations_rank_and_dispatch_by_instance(tmp_path, monkeypatch):
    snap, unit = scene()
    snap["character"].update(health=10, in_combat=True)
    snap["event_sequence"] = 0
    snap["equipment"] = []
    proc = (9, 1, 0, 0, 0, 0)
    snap["inventory"] = [
        dict(entry=i, name=f"Item {i}", guid=hex(100 + i), item_spells=effects)
        for i, effects in enumerate(
            [
                (proc,),
                (proc, (1, 0, 0, 0, 4, 0)),
                ((2, 0, 0, 0, 8, 0),),
                ((3, 0, 0, 0, 0, 0),),
                ((4, 0, 0, 0, 0, 0),),
            ]
        )
    ]
    snap["inventory"][-1]["inventory_type"] = 12
    catalog = {
        1: spell(1, "caster", base_heal=(70, 90)),
        2: spell(2, "caster"),
        3: spell(3, "caster", out_of_combat_only=True),
        4: spell(4, "caster"),
    }
    monkeypatch.setattr("wowswarm.player.load_spell_catalog", lambda _: catalog)
    player = SimpleNamespace(
        _client=SimpleNamespace(
            spells=set(),
            skills=lambda: [],
            settings=SimpleNamespace(data_dir=None),
            cooldown=lambda sid, category: {"remaining_ms": int(category == 8)},
        ),
        snapshot=lambda: snap,
        combat_metadata=lambda: {},
        events=lambda *a, **kw: [],
    )
    player.combat_items = lambda s: PlayerAPI.combat_items(player, s)
    assert [i["entry"] for i, _ in player.combat_items(snap)] == [1]
    snap["equipment"] = [snap["inventory"][-1]]
    assert [i["entry"] for i, _ in player.combat_items(snap)] == [1, 4]
    policy = AbilityPolicy(player, tmp_path / "agent", seed=11)

    async def action(name, *args):
        if name == "face":
            return {}
        assert name == "use_item" and args == (101, None)
        unit["alive"] = False
        snap["character"]["health"] += 75
        return dict(result="launched")

    ctx = SimpleNamespace(snapshot=lambda **kw: snap, action=action)
    assert asyncio.run(policy.fight(ctx, unit["guid"], None)).status == "done"
    assert policy.memory[0]["action"] == "ability:item:1"


def test_interim_feedback_is_replaced_once_on_interruption(tmp_path):
    snap, unit = scene(1)
    policy = AbilityPolicy(SimpleNamespace(snapshot=lambda: snap), tmp_path / "agent", seed=11)
    steps = [step()]
    steps[0]["observed"]["failed"] = 1
    steps[0]["inputs"] = context(snap, unit, None, 0, 1)
    pending = policy._pending(steps, [], unit["guid"])
    opt, row = policy.choose(snap, unit, {1: spell(1, base_damage=1)}, None, 0, pending=pending)
    assert opt.spell == 0 and len(row["alternatives"]) == 2
    assert not policy.memory
    policy.finish(steps + [step(5)], [], unit["guid"], None)
    assert len(policy.memory) == 1 and policy.memory[0]["outcomes"]["return"] < 0
