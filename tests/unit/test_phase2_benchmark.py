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
