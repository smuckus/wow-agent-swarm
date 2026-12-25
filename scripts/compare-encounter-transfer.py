"""Summarize saved transfer reports. No credentials or running server required."""

import argparse
import json
from pathlib import Path


def summarize(report):
    arms = (report["control"], report["experienced"])
    full = all(
        arm["history"]["observed_tactics"] == {"fight": 4, "retreat": 4}
        and not arm["history"]["unfilled_assignments"]
        for arm in arms
    )
    decisions = report["first_decisions"]
    comparison = report.get("comparison", "memory_off_vs_on")
    models = comparison == "weighted_vs_local"
    frozen = all(
        not arm["encounters"]["learn"]
        and arm["encounters"]["use_experience"] == (models or bool(index))
        and arm["encounters"].get("local_models", False) == (models and bool(index))
        for index, arm in enumerate(arms)
    )
    matched = bool(report["matched_start"] and frozen and all(decisions))
    complete = matched and full and not report["followup_censored"]
    delta = report["paired_delta"]
    return {
        "comparison": comparison,
        "start": f"{report['case']}-{report['pair']}",
        "tactics": [d and d["tactic"] for d in decisions],
        "basis": decisions[1] and decisions[1]["basis"],
        "xp": [arm["xp"] for arm in arms],
        "deaths": [arm["deaths"] for arm in arms],
        "extra_pulls": [arm["additional_attackers"] for arm in arms],
        "seconds": [round(arm["elapsed_seconds"], 1) for arm in arms],
        "full_training": full,
        "matched": matched,
        "exact_bands": report["strict_context"],
        "censored": report["followup_censored"],
        "changed": report["decision_changed"],
        "win": bool(complete and report["transfer_observed"]),
        "regression": matched
        and (delta["deaths"] > 0 or delta["additional_attackers"] > 0 or delta["xp"] < 0),
    }


def compare(roots):
    # Preserve every attempt. A repeat of the same start is not replication.
    attempts = [
        summarize(json.loads(path.read_text()))
        for root in roots
        for path in sorted(root.rglob("held-out-encounter-pair.json"))
        if not path.parent.is_symlink()
    ]
    if len({row["comparison"] for row in attempts}) > 1:
        raise ValueError("Report memory transfer and controller comparisons separately")
    wins = sorted({row["start"] for row in attempts if row["win"]})
    regressions = sorted({row["start"] for row in attempts if row["regression"]})
    return {"attempts": attempts, "winning_starts": wins, "matched_regressions": regressions}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", type=Path, nargs="+", help="Pytest artifact directories")
    print(json.dumps(compare(parser.parse_args().roots), indent=2))
