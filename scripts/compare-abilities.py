#!/usr/bin/env python3
"""Summarize the matched live ability experiment, keeping training separate."""

import argparse
import json
import math
import statistics
from collections import Counter
from pathlib import Path

from wowswarm.client.spells import load_spell_catalog


def summarize(bouts, book):
    kills = deaths = 0
    casts = Counter()
    for row in bouts:
        deaths += not row["end"]["alive"]
        if row["credit"]:
            (credit,) = row["credit"]
            target = credit["target"]
            if (
                credit["exp_type"] != "kill"
                or credit["total_exp"] <= 0
                or (target >> 24) & 0xFFFFFF != row["entry"]
                or row.get("target", target) != target
            ):
                raise ValueError("Inconsistent XP evidence")
            kills += 1
        # Exclude automatic procs such as retaliatory auras. A chosen
        # ability requires both a successful request and a launch event.
        launches = Counter(row["casts"])
        for action, sid, status, _ in row["calls"]:
            if action != "cast" or status != "launched":
                continue
            if not launches[sid]:
                raise ValueError("Missing spell launch evidence")
            launches[sid] -= 1
            info = book.get(sid)
            name = f"{info.name} {info.rank}".strip() if info else str(sid)
            casts[name] += 1

    decisions = [d for r in bouts for d in r.get("decisions", [])]
    times = sorted(d["cpu_ms"] for d in decisions)
    fight = statistics.mean(b["seconds"] for b in bouts)
    recovery = statistics.mean(b["recovery"] for b in bouts)

    def change(stat):
        return statistics.mean(b["start"][stat] - b["end"][stat] for b in bouts)

    def overrides(rows):
        return sum(
            not d["explored"] and d["name"] != d["cold"]
            for r in rows
            for d in r.get("decisions", [])
        )

    return dict(
        pulls=len(bouts),
        kills=kills,
        deaths=deaths,
        fight_s=round(fight, 2),
        recovery_s=round(recovery, 2),
        kills_per_minute=round(60 * kills / (len(bouts) * (fight + recovery)), 3),
        hp_spent=round(change("health"), 2),
        mana_spent=round(change("mana"), 2) if bouts[0]["start"]["max_mana"] else None,
        casts=dict(casts.most_common()),
        choices=len(decisions),
        exploration=sum(d["explored"] for d in decisions),
        learned_overrides=overrides(bouts),
        first_bout_overrides=overrides(bouts[:1]),
        p95_cpu_ms=round(times[math.ceil(0.95 * len(times)) - 1], 3) if times else None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    book = load_spell_catalog()
    report = {}
    for name in ("mage", "druid", "warrior"):
        for arm in ("starter", "fresh", "experienced"):
            path = args.results / f"{name}-{arm}" / "results.json"
            rows = json.loads(path.read_text())
            phases = {"familiar": 4, "unfamiliar": 4}
            if arm == "experienced":
                phases["training"] = 8
            if Counter(r["phase"] for r in rows) != phases:
                raise ValueError(f"Incomplete series in {path}")
            report[path.parent.name] = {
                phase: summarize([r for r in rows if r["phase"] == phase], book) for phase in phases
            }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
