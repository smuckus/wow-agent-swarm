import json
import re
from pathlib import Path

from wowswarm.evaluation import phase2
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


def test_baseline_resumes_only_unfinished_arms(tmp_path, monkeypatch):
    realm = {"host": "fixture"}
    partial = tmp_path / "earlier.json"
    partial.write_text(
        json.dumps(
            {
                "mode": "baseline",
                "revision": "old-revision",
                "realm": realm,
                "complete": False,
                "rows": [
                    {"id": "Q1", "scripted": {"status": "passed"}, "planner": {"status": "failed"}},
                    {"id": "C1", "scripted": {"status": "passed"}},
                ],
            }
        )
    )
    output = tmp_path / "next"
    output.mkdir()
    called = []

    def score(row, directory, **kwargs):
        called.append(row.id)
        return {"status": "passed"}

    monkeypatch.setattr(phase2, "realm_endpoint", lambda: realm)
    monkeypatch.setattr(phase2, "_score_row", score)
    report = phase2.run_baseline(
        output, ["Q1", "C1"], isolated_realm=False, resume_reports=[partial]
    )
    q1, c1 = report["rows"]
    assert report["complete"]
    assert called == ["C1"]
    assert q1["planner"]["status"] == "failed"
    assert q1["planner"]["source_revision"] == "old-revision"
    assert c1["scripted"]["source_report"] == str(partial)
    assert "source_report" not in c1["planner"]


def test_pytest_call_and_teardown_records_describe_one_scenario(tmp_path, monkeypatch):
    def run(command, **kwargs):
        Path(command[command.index("--junitxml") + 1]).write_text(
            '<testsuite><testcase classname="tests" name="test_case"><failure/></testcase>'
            '<testcase classname="tests" name="test_case"><error/></testcase></testsuite>'
        )
        return phase2.subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(phase2.subprocess, "run", run)
    status, reason = phase2._run_test("tests::test_case", tmp_path / "test", {})
    assert status == "failed"
    assert "both a test failure and an error" in reason
