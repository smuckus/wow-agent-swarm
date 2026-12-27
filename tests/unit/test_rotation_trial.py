import pytest

from wowswarm.evaluation.encounter_script import EncounterScript
from wowswarm.evaluation.rotation_trial import abilities, available, check, matched_mages, profile


def spell(name, rank=1, **kw):
    return (
        dict(
            name=name,
            rank=f"Rank {rank}",
            power_type="mana",
            power_cost=100,
            max_range_yards=30,
            description="damage",
            passive=False,
            ready=True,
        )
        | kw
    )


def mage(tree, active):
    return {
        "level": 40,
        "talents": {
            "class": "mage",
            "tabs": [
                dict(
                    name=tree,
                    talents=[
                        dict(name=name, current_rank=1, ranks=[dict(description=name)])
                        for name in (active, "Improved " + tree)
                    ],
                )
            ],
        },
        "spellbook": [
            spell("Bolt", 2),
            spell("Bolt"),
            spell(active),
            spell("Improved " + tree, passive=True),
        ],
    }


def test_matched_spellbooks_preserve_passives_and_original_input():
    fire = mage("Fire", "Combustion")
    frost = mage("Frost", "Ice Barrier")
    pair = matched_mages(fire, frost)
    a, b = [profile(m) for m in pair.values()]
    assert a["spellbook"] == b["spellbook"] == {"Bolt": ["Rank 2", 100, 30, "damage"]}
    assert a["learned_talents"] != b["learned_talents"]
    assert list(profile(fire)["spellbook"]) == ["Bolt", "Combustion"]


def test_runtime_checks_the_current_ready_set_even_after_successful_probes():
    source = """def rotation(s):
    if 'Bolt' in s.ready and 'Bolt' not in s.debuffs:
        return 'Bolt'
    return 'basic'
"""
    raw = mage("Fire", "Combustion")
    assert not check(raw, source)["errors"]
    assert check(raw, source.replace("return 'basic'", "return 'Improved Fire'"))["errors"]
    assert check(raw, "def rotation(s): return 'Bolt'")["invalid"] > 0
    s = dict(ready={"Bolt", "basic"}, debuffs=set())
    script = EncounterScript(source, rotation=True)
    assert script.decide(s) == "Bolt"
    s["debuffs"].add("Bolt")
    assert script.decide(s) == "basic"
    s["ready"].clear()
    with pytest.raises(ValueError, match="unavailable"):
        script.decide(s)


def test_cooldown_cost_range_and_form():
    book = abilities(
        [spell("Smite"), spell("Blast", ready=False), spell("Bolt", min_range_yards=5)]
    )
    state = dict(buffs={"Shadowform"}, power=0, distance=2)
    assert available(book, state) == {"wait", "basic"}
    assert available(book, state, live=True) == {"wait", "basic"}
    state.update(power=200, distance=10)
    assert available(book, state, live=True) == {"wait", "basic", "Bolt"}
    assert available(book, state) == {"wait", "basic", "Bolt", "Blast"}


@pytest.mark.parametrize(
    "source",
    [
        "def rotation(s, routes): return 'wait'",
        "def rotation(s): return s.shot_ready",
        "def rotation(s): return s.__dict__",
        "def rotation(s): return s.cast('Bolt')",
        "def rotation(s):\n    for r in routes: return r.id",
        "def rotation(s): return 'basic'\ndef rotation(s): return 'wait'",
    ],
)
def test_rotation_has_no_client_or_routes(source):
    with pytest.raises(ValueError):
        EncounterScript(source, rotation=True)
