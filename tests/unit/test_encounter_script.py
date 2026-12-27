import pytest

from wowswarm.evaluation.encounter_script import EncounterScript, diagnose, probes, sequence

# Mechanical fixture for the interpreter only. The author receives no starter program.
PROGRAM = """
def pull(s):
    if s.hp / s.max_hp < 0.4:
        return 'defer'
    if s.shot_ready:
        return 'shot'
    return 'approach' if s.distance > 5 else 'attack'

def combat(s):
    if s.fight_death is not None and s.retreat_death is not None:
        if s.fight_death > s.retreat_death:
            return 'retreat'
    if s.distance > 5:
        return 'approach'
    if s.strike_ready:
        return 'strike'
    return 'wait' if s.melee_on else 'attack'

def escape(s, routes):
    best = None
    score = -float('inf')
    for r in routes:
        if r.gain < 0:
            continue
        rank = r.gain - r.pressure
        if r.death is not None:
            rank -= r.death
        if rank > score:
            score = rank
            best = r
    return best.id if best is not None else 'blocked'
"""


def test_complete_encounter_with_new_observations():
    script = EncounterScript(PROGRAM)
    before = sequence(script)
    assert [row["command"] for row in before] == [
        "shot",
        "strike",
        "attack",
        "wait",
        "retreat",
        "right",
        "left",
    ]
    assert sequence(script) == before
    assert not any("error" in row for row in diagnose(PROGRAM))


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os')",
        "s.__class__",
        "r.field",
        "float(s.hp)",
        "routes[0]",
        "s.hp ** 99",
        "'x' * 999999999",
        "open('/etc/hosts')",
        "(lambda: 1)()",
    ],
)
def test_unsafe_or_invalid_code_cannot_run_even_in_unused_branch(expression):
    program = PROGRAM.replace("return 'defer'", "return " + expression)
    with pytest.raises(ValueError):
        script = EncounterScript(program)
        script.decide(list(probes())[1][1])


def test_budget_and_unavailable_actions():
    source = "def decide(s, routes):\n"
    for depth in range(1, 6):
        source += "    " * depth + "for r in routes:\n"
    source += "    " * 6 + "x = r.id\n    return 'blocked'"
    script = EncounterScript(source)
    with pytest.raises(ValueError, match="budget"):
        script.decide({"escaping": True}, [dict(id=str(i)) for i in range(8)])
    with pytest.raises(ValueError, match="more than eight"):
        script.decide({"escaping": True}, [{}] * 9)
    _, state, _ = next(probes())
    with pytest.raises(ValueError, match="illegal command"):
        EncounterScript(PROGRAM.replace("return 'shot'", "return 'retreat'")).decide(state)


def test_stale_exit_and_missing_forecast_are_not_valid_commands():
    script = EncounterScript("def decide(s, routes): return 'yesterday'")
    with pytest.raises(ValueError, match="illegal command"):
        script.decide({"escaping": True}, [dict(id="today")])
    with pytest.raises(ValueError, match="invalid decision"):
        EncounterScript(
            "def decide(s, routes): return 'defer' if s.fight_death > 0.5 else 'attack'"
        ).decide(dict(fight_death=None))


def test_readiness_sweep_detects_unguarded_shot():
    from wowswarm.evaluation.encounter_script import stress

    result = stress(EncounterScript(PROGRAM))
    assert result["cases"] == 468 and not result["invalid"]
    broken = stress(EncounterScript(PROGRAM.replace("if s.shot_ready:", "if s.distance > 5:")))
    assert broken["invalid"] and any("shot" in err for err in broken["examples"])


def test_replay_uses_time_cutoff_and_keeps_labels_out_of_script():
    import json
    import runpy
    import sqlite3
    from pathlib import Path

    tools = runpy.run_path(str(Path(__file__).parents[2] / "scripts/encounter-script-trial.py"))
    db = sqlite3.connect(":memory:")
    db.executescript("""
    CREATE TABLE decisions (id, stamp, scope, chosen, details);
    CREATE TABLE transitions (decision, action, labels);
    """)
    inputs = dict(
        health=85,
        max_health=120,
        attackers=0,
        distance=23,
        target_hp=1,
        target_delta=0,
        hostile_count=1,
        target_pack=0,
    )
    body = json.dumps(dict(alternatives=[dict(name="proceed", inputs=inputs)]))
    for i in (1, 2, 3):
        db.execute("INSERT INTO decisions VALUES (?,?,'approach','proceed',?)", (i, i, body))
        db.execute(
            "INSERT INTO transitions VALUES (?,'skill:fight',?)", (i, json.dumps(dict(death=i % 2)))
        )
    rows = list(tools["replay"](db, 1, EncounterScript(PROGRAM)))
    db.close()
    assert [r["id"] for r in rows] == [2, 3]
    assert [r["historical_death"] for r in rows] == [0, 1]
    assert rows[0]["state"] == rows[1]["state"]
    assert [r["result"] for r in rows] == ["approach", "approach"]
