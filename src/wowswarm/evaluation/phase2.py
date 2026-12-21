"""Run the frozen Phase 2 matrix against disposable live-server fixtures."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from wowswarm.config import ServerSettings

from .support import write_report


@dataclass(frozen=True)
class Scenario:
    id: str
    time_budget: int
    death_budget: int
    scripted_test: str | None = None
    planner_test: str | None = None
    blocker: str | None = None
    isolated_realm: bool = False


def preflight(row: str) -> str:
    return f"tests/server/test_phase2_preflight.py::test_scored_fixture[{row}]"


def service(test: str) -> str:
    return f"tests/server/test_phase2_services.py::{test}"


def travel(test: str) -> str:
    return f"tests/server/test_phase2_travel.py::{test}"


def exchange(test: str) -> str:
    return f"tests/server/test_phase2_exchange.py::{test}"


def combat(test: str) -> str:
    return f"tests/server/test_phase2_combat.py::{test}"


SCENARIOS = (
    Scenario(
        "Q1",
        450,
        0,
        preflight("Q1"),
        "tests/server/test_m3_quest_baseline.py::test_sarkoth_quest_chain_with_real_model_and_restart",
    ),
    Scenario("C1", 420, 1, preflight("C1"), combat("test_c1_combat_and_interrupted_travel")),
    Scenario("C2", 300, 0, preflight("C2"), combat("test_c2_armor_and_net")),
    Scenario("Q2", 480, 0, preflight("Q2"), combat("test_q2_taming_the_beast")),
    Scenario("T1", 1200, 1, preflight("T1"), travel("test_t1_unknown_road")),
    Scenario("T2", 600, 0, preflight("T2"), travel("test_t2_guard_and_sign")),
    Scenario("T3", 1800, 0, preflight("T3"), travel("test_t3_taxi_round_trip")),
    Scenario("T4", 900, 0, preflight("T4"), travel("test_schedule_transport[T4]")),
    Scenario("T5", 1100, 0, preflight("T5"), travel("test_schedule_transport[T5]")),
    Scenario("T6", 900, 0, preflight("T6"), travel("test_schedule_transport[T6]")),
    Scenario("T7", 420, 0, preflight("T7"), travel("test_t7_stockades_round_trip")),
    Scenario("T8", 300, 0, preflight("T8"), service("test_t8_hearthstone")),
    Scenario("S1", 240, 0, preflight("S1"), service("test_s1_vendor_cycle")),
    Scenario("S2", 180, 0, preflight("S2"), service("test_s2_equipment_round_trip")),
    Scenario(
        "S3",
        300,
        0,
        preflight("S3"),
        "tests/server/test_phase2_planner.py::test_planner_repairs_weapon",
    ),
    Scenario("S4", 240, 0, preflight("S4"), service("test_s4_paladin_training")),
    Scenario("S5", 180, 0, preflight("S5"), service("test_s5_spend_talent_point")),
    Scenario("S6", 300, 0, preflight("S6"), exchange("test_s6_text_mail"), isolated_realm=True),
    Scenario("S7", 480, 0, preflight("S7"), exchange("test_s7_auction"), isolated_realm=True),
    Scenario(
        "S8",
        900,
        0,
        "tests/server/test_m2_professions.py::"
        "test_professions_learn_gather_and_craft_with_server_verified_state",
        "tests/server/test_phase2_planner.py::test_planner_learns_gathers_and_crafts",
    ),
    Scenario("P1", 360, 0, preflight("P1"), exchange("test_p1_rendezvous")),
)

SUITE_TIME_BUDGET = 12_050
SUITE_DEATH_BUDGET = 1
MANIFEST = Path("docs/phase-2-benchmark.md")


def revision() -> str:
    return subprocess.check_output(("git", "rev-parse", "HEAD"), text=True).strip()


def manifest_digest() -> str:
    return hashlib.sha256(MANIFEST.read_bytes()).hexdigest()


def realm_endpoint() -> dict:
    settings = ServerSettings.from_env()
    return {
        "host": settings.host,
        "world_host": settings.world_host,
        "database_port": settings.db_port,
        "soap_port": settings.soap_port,
        "navigation_url": settings.navigation_url,
    }


def _run_test(node: str, directory: Path, env: dict[str, str]) -> tuple[str, str | None]:
    directory.mkdir()
    xml = directory / "pytest.xml"
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-n",
        "0",
        "--long-scenarios",
        "--tb=short",
        "--junitxml",
        str(xml),
        "--basetemp",
        str(directory / "fixtures"),
        node,
    ]
    with (directory / "pytest.log").open("w") as log:
        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env, check=False)
    if not xml.exists():
        return "failed", f"pytest exited {result.returncode} without a test report"
    try:
        records = list(ET.parse(xml).iter("testcase"))
    except ET.ParseError:
        return "failed", "pytest produced an incomplete test report"
    cases = {(row.get("classname"), row.get("name")) for row in records}
    if len(cases) != 1:
        return "failed", f"expected one test case, got {len(cases)}"
    failures = any(row.find("failure") is not None for row in records)
    errors = any(row.find("error") is not None for row in records)
    if failures and errors:
        return "failed", "pytest reported both a test failure and an error; see pytest.log"
    if failures or errors:
        return "failed", "see pytest.log for the comparator, observer or teardown failure"
    skipped = records[0].find("skipped")
    if skipped is not None:
        return "blocked", skipped.get("message", "test skipped")
    if result.returncode:
        return "failed", f"pytest exited {result.returncode}; see pytest.log"
    return "passed", None


def _checkpoint(report: dict, path: Path) -> None:
    pending = path.with_suffix(".pending")
    write_report(report, pending)
    pending.replace(path)


def run_preflight(output: Path, *, isolated_realm: bool) -> dict:
    report = {
        "mode": "preflight",
        "revision": revision(),
        "manifest_sha256": manifest_digest(),
        "realm": realm_endpoint(),
        "isolated_realm": isolated_realm,
        "complete": False,
        "rows": [],
    }
    report_path = output / "preflight.json"
    _checkpoint(report, report_path)
    env = {
        **os.environ,
        "WOWSWARM_REQUIRE_SERVER": "1",
        "WOWSWARM_PHASE2_PREFLIGHT": "1",
        "WOWSWARM_PHASE2_AUDIT": "1",
    }
    if isolated_realm:
        env["WOWSWARM_PHASE2_ISOLATED_REALM"] = "1"
    for scenario in SCENARIOS:
        log = None
        if scenario.scripted_test is None:
            status, reason = "blocked", scenario.blocker
        elif scenario.isolated_realm and not isolated_realm:
            status, reason = "blocked", "requires an isolated evaluation realm"
        else:
            directory = output / scenario.id
            status, reason = _run_test(scenario.scripted_test, directory, env)
            log = str(directory / "pytest.log")
        report["rows"].append({"id": scenario.id, "status": status, "reason": reason, "log": log})
        print(f"{scenario.id} {status}" + (f" — {reason}" if reason else ""), flush=True)
        _checkpoint(report, report_path)
    report["complete"] = True
    _checkpoint(report, report_path)
    return report


def scoring_blockers(report: dict, current_revision: str, digest: str) -> list[str]:
    blockers = []
    if (
        report.get("mode") != "preflight"
        or report.get("complete") is not True
        or report.get("revision") != current_revision
        or report.get("manifest_sha256") != digest
    ):
        blockers.append("requires a complete scripted preflight for this revision and manifest")
    rows = report.get("rows", [])
    if [row.get("id") for row in rows] != [scenario.id for scenario in SCENARIOS] or any(
        row.get("status") != "passed" for row in rows
    ):
        blockers.append("every scripted preflight row must pass")
    unimplemented = [scenario.id for scenario in SCENARIOS if scenario.planner_test is None]
    if unimplemented:
        blockers.append("missing real-planner adapters for " + ", ".join(unimplemented))
    return blockers


def _score_row(scenario: Scenario, output: Path, *, isolated_realm: bool = False) -> dict:
    benchmark = output / "benchmark.json"
    env = {
        **os.environ,
        "WOWSWARM_REQUIRE_SERVER": "1",
        "WOWSWARM_PHASE2_AUDIT": "1",
        "WOWSWARM_PHASE2_SCORE": "1",
        "WOWSWARM_MODEL_TEMPERATURE": "0",
        "WOWSWARM_BENCHMARK_REPORT": str(benchmark),
        "WOWSWARM_PHASE2_TIME_BUDGET_SECONDS": str(scenario.time_budget),
        "WOWSWARM_PHASE2_DEATH_BUDGET": str(scenario.death_budget),
    }
    if isolated_realm:
        env["WOWSWARM_PHASE2_ISOLATED_REALM"] = "1"
    assert scenario.planner_test is not None
    status, reason = _run_test(scenario.planner_test, output, env)
    if status != "passed":
        row = {"id": scenario.id, "status": status, "reason": reason}
        trial = next((output / "fixtures").glob("*/agent/report.json"), None)
        if trial is not None:
            details = json.loads(trial.read_text())
            row.update(
                elapsed_seconds=details["elapsed_seconds"],
                deaths=details["deaths"],
                planner_calls=details["planner"]["calls"],
                report=str(trial),
            )
        return row
    if not benchmark.exists():
        return {"id": scenario.id, "status": "failed", "reason": "missing server-verified report"}
    details = json.loads(benchmark.read_text())
    elapsed = details["elapsed_seconds"]
    deaths = details["deaths"]
    passed = (
        details["completed"] and elapsed <= scenario.time_budget and deaths <= scenario.death_budget
    )
    return {
        "id": scenario.id,
        "status": "passed" if passed else "failed",
        "elapsed_seconds": elapsed,
        "deaths": deaths,
        "planner_calls": details["planner"]["calls"],
        "report": str(benchmark),
    }


def baseline_results(paths: list[Path], realm: dict) -> dict[tuple[str, str], dict]:
    """Use the most recent recorded attempt for each completed baseline arm."""
    completed = {}
    for path in paths:
        report = json.loads(path.read_text())
        if report.get("mode") != "baseline" or report.get("realm") != realm:
            raise ValueError(f"baseline report must be from the same realm: {path}")
        for row in report["rows"]:
            for arm in ("scripted", "planner"):
                result = row.get(arm, {})
                if result.get("status") not in {"passed", "failed"}:
                    continue
                completed[row["id"], arm] = {
                    "source_revision": report["revision"],
                    "source_report": str(path.resolve()),
                    **result,
                }
    return completed


def run_baseline(
    output: Path, ids: list[str], *, isolated_realm: bool, resume_reports: list[Path] | None = None
) -> dict:
    """Measure a diagnostic sweep and keep partial and failed results."""
    report = {
        "mode": "baseline",
        "revision": revision(),
        "manifest_sha256": manifest_digest(),
        "realm": realm_endpoint(),
        "complete": False,
        "rows": [],
    }
    if resume_reports:
        report["resumed_from"] = [str(path.resolve()) for path in resume_reports]
    prior = baseline_results(resume_reports or [], report["realm"])
    report_path = output / "baseline.json"
    _checkpoint(report, report_path)
    env = {
        **os.environ,
        "WOWSWARM_REQUIRE_SERVER": "1",
        "WOWSWARM_PHASE2_PREFLIGHT": "1",
        "WOWSWARM_PHASE2_AUDIT": "1",
    }
    if isolated_realm:
        env["WOWSWARM_PHASE2_ISOLATED_REALM"] = "1"
    for scenario in SCENARIOS:
        if ids and scenario.id not in ids:
            continue
        row = {
            "id": scenario.id,
            **{
                arm: prior[scenario.id, arm]
                for arm in ("scripted", "planner")
                if (scenario.id, arm) in prior
            },
        }
        report["rows"].append(row)
        if scenario.isolated_realm and not isolated_realm:
            blocked = {"status": "blocked", "reason": "requires an isolated evaluation realm"}
            row.setdefault("scripted", blocked)
            row.setdefault("planner", blocked)
        else:
            if "scripted" not in row and scenario.scripted_test:
                directory = output / f"{scenario.id}-scripted"
                status, reason = _run_test(scenario.scripted_test, directory, env)
                row["scripted"] = {
                    "status": status,
                    "reason": reason,
                    "log": str(directory / "pytest.log"),
                }
            elif "scripted" not in row:
                row["scripted"] = {"status": "blocked", "reason": scenario.blocker}
            _checkpoint(report, report_path)
            if "planner" not in row and scenario.planner_test:
                directory = output / f"{scenario.id}-planner"
                row["planner"] = _score_row(scenario, directory, isolated_realm=isolated_realm)
                row["planner"]["log"] = str(directory / "pytest.log")
            elif "planner" not in row:
                row["planner"] = {"status": "blocked", "reason": "missing real-planner adapter"}
        print(
            f"{scenario.id} scripted {row['scripted']['status']}, "
            f"planner {row['planner']['status']}",
            flush=True,
        )
        _checkpoint(report, report_path)
    report["complete"] = True
    _checkpoint(report, report_path)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "score", "baseline"))
    parser.add_argument("--output", required=True, type=Path, help="new private result directory")
    parser.add_argument("--preflight-report", type=Path)
    parser.add_argument("--scenario", action="append", choices=[row.id for row in SCENARIOS])
    parser.add_argument(
        "--resume-report",
        type=Path,
        action="append",
        help="reuse completed arms from an earlier diagnostic baseline on this realm",
    )
    parser.add_argument(
        "--isolated-realm",
        action="store_true",
        help="confirm mail and auction counterparties are isolated from persistent accounts",
    )
    args = parser.parse_args()
    if not MANIFEST.is_file():
        parser.error("run from the repository root")
    if (args.scenario or args.resume_report) and args.mode != "baseline":
        parser.error("--scenario and --resume-report are only available for a diagnostic baseline")
    if subprocess.run(("git", "diff", "--quiet", "HEAD", "--"), check=False).returncode:
        parser.error("commit tracked benchmark changes before running the gate")
    if args.mode == "score":
        if args.preflight_report is None:
            parser.error("score requires --preflight-report")
        report = json.loads(args.preflight_report.read_text())
        blockers = scoring_blockers(report, revision(), manifest_digest())
        if report.get("realm") != realm_endpoint():
            blockers.append("score must use the same realm endpoints as preflight")
        if not args.isolated_realm or report.get("isolated_realm") is not True:
            blockers.append("score requires the isolated evaluation realm from preflight")
        if blockers:
            print("\n".join(blockers), file=sys.stderr)
            return 1
    output = args.output.resolve()
    output.mkdir(mode=0o700)
    if args.mode == "preflight":
        results = run_preflight(output, isolated_realm=args.isolated_realm)
        return int(any(row["status"] != "passed" for row in results["rows"]))
    if args.mode == "baseline":
        results = run_baseline(
            output,
            args.scenario or [],
            isolated_realm=args.isolated_realm,
            resume_reports=args.resume_report,
        )
        return int(
            any(
                row[arm]["status"] != "passed"
                for row in results["rows"]
                for arm in ("scripted", "planner")
            )
        )
    report = {
        "mode": "score",
        "revision": revision(),
        "manifest_sha256": manifest_digest(),
        "sweeps": [],
        "complete": False,
    }
    report_path = output / "exit-gate.json"
    _checkpoint(report, report_path)
    for number in (1, 2):
        sweep = output / f"sweep-{number}"
        sweep.mkdir()
        current = {"number": number, "rows": [], "passed": False}
        report["sweeps"].append(current)
        for scenario in SCENARIOS:
            current["rows"].append(
                _score_row(scenario, sweep / scenario.id, isolated_realm=args.isolated_realm)
            )
            _checkpoint(report, report_path)
        current["elapsed_seconds"] = sum(row.get("elapsed_seconds", 0) for row in current["rows"])
        current["deaths"] = sum(row.get("deaths", 0) for row in current["rows"])
        current["passed"] = (
            all(row["status"] == "passed" for row in current["rows"])
            and current["elapsed_seconds"] <= SUITE_TIME_BUDGET
            and current["deaths"] <= SUITE_DEATH_BUDGET
        )
        _checkpoint(report, report_path)
    report["complete"] = True
    _checkpoint(report, report_path)
    return int(not all(sweep["passed"] for sweep in report["sweeps"]))


if __name__ == "__main__":
    raise SystemExit(main())
