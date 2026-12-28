import random
import runpy
from collections import Counter
from pathlib import Path

import pytest

from wowswarm.evaluation.encounter_script import EncounterScript
from wowswarm.evaluation.frost_evolution import GENES, fitness, population, program
from wowswarm.evaluation.frost_trials import PROGRAM, read


def test_population_reproducible_mutates_and_preserves_elites():
    rng = random.Random(217)
    cohort = population(rng)
    assert cohort == population(random.Random(217))
    elite = cohort[:4]
    children = population(rng, elite)
    assert children[:4] == elite
    assert len({program(child) for child in children}) == len(children) == 16
    for child in children:
        assert all(child[k] in values for k, values in GENES.items())
        EncounterScript(program(child), cycle=True)
    assert any(
        child[k] not in [parent[k] for parent in elite] for child in children[4:] for k in GENES
    )


def test_stock_last_unit_and_readiness_change_the_executed_decision():
    genes = population(random.Random(42))[0]
    script = EncounterScript(program(dict(genes, drink=0.8, last_drink=0.3)), cycle=True)
    state = dict(ready={"drink", "done"}, drink_count=2, power=500, max_power=1000)
    for phase in ("prepare", "recover"):
        assert script.decide(state, phase=phase) == "drink"
        assert script.decide(dict(state, drink_count=1), phase=phase) == "done"
        assert script.decide(dict(state, drink_count=1, power=100), phase=phase) == "drink"
        assert script.decide(dict(state, ready={"done"}), phase=phase) == "done"


def test_combat_order_and_reserve_are_executable():
    genes = population(random.Random(52))[0]
    script = EncounterScript(program(dict(genes, reserve=0.3)), cycle=True)
    state = dict(ready={"basic", *genes["order"]}, power=500, max_power=1000)
    assert script.decide(state) == genes["order"][0]
    assert script.decide(dict(state, power=100)) == "basic"


def test_completion_beats_partial_progress_and_speed_breaks_ties():
    def series(kills, seconds):
        return dict(kills=kills, complete=kills == 6, death=kills < 6, seconds=seconds)

    slow = series(6, 300)
    fast = series(6, 150)
    death = series(5, 60)
    assert fitness([fast, slow]) > fitness([slow, slow]) > fitness([death, death])
    assert fitness([slow, death]) > fitness([death, death])


def test_evaluation_design_and_resume(tmp_path, monkeypatch):
    driver = runpy.run_path(str(Path("scripts/frost-evolve.py")))
    original = tmp_path / "baseline"
    original.mkdir()
    (original / PROGRAM).write_text("frozen")
    calls = []

    def measure(batch, lane, arm, directory, enemy, *, flat):
        assert flat
        calls.append((batch.name, lane, arm, directory.name, enemy))
        return dict(kills=6, death=False, complete=True, seconds=150, site=lane)

    run = driver["run"]
    monkeypatch.setitem(run.__globals__, "series", measure)
    monkeypatch.setitem(run.__globals__, "check", lambda *a, **k: {"errors": []})
    run(tmp_path, {}, original, 217, flat=True)
    assert len(calls) == 160
    for gen in ("generation-0", "generation-1"):
        train = [c for c in calls if c[0] == gen]
        assert sorted(c[1] for c in train) == list(range(32))
        assert {(c[2], c[4]) for c in train} == {
            (str(i), e) for i in range(16) for e in (2559, 1150)
        }
    test = [c for c in calls if c[0] == "validation"]
    assert {c[4] for c in test} == {2248}
    assert Counter(c[3] for c in test if c[2] == "random") == {str(i): 2 for i in range(16)}
    design = read(tmp_path / "validation" / "design.json")
    for i, order in enumerate(design["order"]):
        assert [c[2] for c in test if c[1] == i] == order
        assert set(order) == {"winner", "random", "original"}
    with pytest.raises(ValueError, match="Different experiment"):
        run(tmp_path, {}, original, 217, flat=False)
    with pytest.raises(ValueError, match="Different experiment"):
        run(tmp_path, {}, original, 218, flat=True)
