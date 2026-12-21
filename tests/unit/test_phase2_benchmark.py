import re

from wowswarm.evaluation.phase2 import (
    MANIFEST,
    SCENARIOS,
    SUITE_TIME_BUDGET,
    scoring_blockers,
)


def test_phase2_catalog_matches_frozen_manifest():
    rows = re.findall(r"^\| ([A-Z]\d+) \|.*\| (\d+) / (\d+) \|$", MANIFEST.read_text(), re.M)

    assert [(row.id, row.time_budget, row.death_budget) for row in SCENARIOS] == [
        (name, int(seconds), int(deaths)) for name, seconds, deaths in rows
    ]
    assert sum(row.time_budget for row in SCENARIOS) == SUITE_TIME_BUDGET
    assert all(row.scripted_test and row.planner_test for row in SCENARIOS)


def test_phase2_score_does_not_accept_skipped_incomplete_or_stale_preflight():
    report = {
        "mode": "preflight",
        "revision": "r1",
        "manifest_sha256": "manifest",
        "complete": False,
        "rows": [{"id": row.id, "status": "passed"} for row in SCENARIOS],
    }
    assert "requires a complete scripted preflight for this revision and manifest" in (
        scoring_blockers(report, "r1", "manifest")
    )

    report["complete"] = True
    assert "requires a complete scripted preflight for this revision and manifest" in (
        scoring_blockers(report, "r2", "manifest")
    )
    assert "every scripted preflight row must pass" not in scoring_blockers(
        report, "r1", "manifest"
    )

    report["rows"][-1]["status"] = "blocked"
    assert "every scripted preflight row must pass" in scoring_blockers(report, "r1", "manifest")


def test_s8_preflight_uses_phase_one_and_scoring_has_its_own_entry_point():
    row = next(row for row in SCENARIOS if row.id == "S8")

    assert row.scripted_test == (
        "tests/server/test_m2_professions.py::"
        "test_professions_learn_gather_and_craft_with_server_verified_state"
    )
    assert row.planner_test == (
        "tests/server/test_phase2_planner.py::test_planner_learns_gathers_and_crafts"
    )
