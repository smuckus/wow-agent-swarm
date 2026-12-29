#!/usr/bin/env python3
"""Read the local fleet benchmark without contacting the agents or the server."""

import argparse
import json
import math
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from wowswarm.runtime.blockers import BlockerLedger, questions


def rows(path):
    with path.open() as fh:
        for line in fh:
            if line.endswith("\n"):
                yield json.loads(line)


def journal_metrics(path, name, guid, begin, end, events):
    """Separate a vanishing or dead target from kill XP paid to this character."""
    claims, credit = defaultdict(list), defaultdict(list)
    activity = Counter()
    own = f"0x{guid:016X}"
    for journal in (path / f"{name}.jsonl", path / f"{name}-reconnect.jsonl"):
        if not journal.exists():
            continue
        for row in rows(journal):
            if begin <= row["t"] < end:
                activity["journal_entries"] += 1
                if (
                    row["kind"] == "entity_moved"
                    and row.get("type") == "player"
                    and row["guid"] != own
                ):
                    activity["other_player_moves"] += 1
                if row["kind"] == "xp_gained" and row.get("exp_type") == "kill":
                    activity["kill_xp_events"] += 1
            if row.get("claim") == "other" and row.get("guid"):
                claims[row["guid"]].append(row["t"])
            if row["kind"] == "xp_gained" and row.get("exp_type") == "kill":
                credit[int(str(row["target"]), 0)].append(row["t"])
    result = Counter()
    start = None
    for row in events:
        if row["kind"] == "local_plan":
            start = row["t"]
        if row["kind"] != "step" or row["action"] != "fight" or start is None:
            continue
        target = row["args"]["target"]
        stop = row["t"]
        other = any(start <= t <= stop for t in claims[target])
        # XP and the visible death can arrive in different updates.
        paid = any(start <= t <= stop + 1 for t in credit[int(target, 16)])
        result["attempts"] += 1
        result["other_claim_observed"] += int(other)
        if row["status"] == "done":
            result["done"] += 1
            result["done_with_kill_xp"] += int(paid)
            result["done_without_xp_with_other_claim"] += int(not paid and other)
    return activity, result


def blocker_summary(actor, events, start):
    """Replay the same ledger for earlier trials. Distinct needs can share a stall."""
    ledger = BlockerLedger(actor["guid"], "Reach level 10.")
    issues = {}
    episodes = {}
    counts = Counter()
    for row in events:
        if row["kind"] == "step":
            ledger.step(row)
        if row["kind"] != "local_progress":
            continue
        ledger.observe(row)
        brief = ledger.pending()
        if brief:
            episodes[brief["episode"]] = brief
        counts.update(b["reason"] for b in row["blockers"])
        for key, question in questions(row):
            second = round(row["t"] - start, 1)
            issue = issues.setdefault(key, dict(**question, first_s=second, reports=0, stalled=0))
            issue["last_s"] = second
            issue["reports"] += 1
            issue["stalled"] += int(bool(brief))
            if question["subject"]:
                issue["subject"] = question["subject"]
    return dict(
        counts=counts,
        totals=dict(
            raw=sum(counts.values()),
            quest_reports=sum(i["reports"] for i in issues.values() if i["quest_id"]),
            unique_quest_issues=sum(bool(i["quest_id"]) for i in issues.values()),
            stalled_quest_issues=sum(bool(i["quest_id"] and i["stalled"]) for i in issues.values()),
            stall_episodes=len(episodes),
        ),
        issues=sorted(issues.values(), key=lambda i: -i["reports"]),
        stalls=list(episodes.values()),
    )


def per_character(path, start, end, actor, server, samples):
    name = actor["name"]
    folder = path / name
    tracker = json.loads((folder / "trial.json").read_text())
    events = [e for e in rows(folder / "decisions.jsonl") if start <= e["t"] <= end]
    steps = [e for e in events if e["kind"] == "step"]
    snapshots = [e for e in events if e["kind"] == "local_progress"]
    work = snapshots[-1] if snapshots else {}
    progress = [start]
    last_quest_change = start
    previous_log = []
    for event in snapshots:
        if event["quests"] != previous_log:
            last_quest_change = event["t"]
            previous_log = event["quests"]
    # Include changes during a long-running skill, even before the next plan.
    previous = (1, 0)
    for sample in samples:
        live = sample["live"].get(name)
        if live:
            current = (live["level"], live["xp"] or 0)
            if current > previous:
                progress.append(sample["t"])
            previous = current
    progress.extend(e["t"] for e in snapshots if e["seconds_without_progress"] == 0)
    progress.sort()
    gaps = [(b - a, a, b) for a, b in zip(progress, progress[1:] + [end], strict=True)]
    length, begin, finish = max(gaps)
    blocked = [e for e in snapshots if begin <= e["t"] < finish]
    attempted = [e for e in steps if begin <= e["t"] < finish]
    records = Counter(e["kind"] for e in events)
    activity, fights = journal_metrics(path, name, actor["guid"], start, end, events)
    return dict(
        name=name,
        race=actor["race"],
        cls=actor["cls"],
        server=server,
        rewards=[r["title"] for r in tracker["rewards"].values()],
        deaths=tracker["deaths"],
        fights=fights,
        activity=activity,
        blockers=blocker_summary(actor, events, start),
        plans=records["local_plan"],
        invalid=records["invalid_action"],
        model_calls=records["model_call"],
        steps=Counter(e["action"] for e in steps),
        completed=Counter(e["action"] for e in steps if e["status"] == "done"),
        seconds_since_progress=round(end - progress[-1]),
        seconds_since_log_change=round(end - last_quest_change),
        active_quests=work.get("quests", []),
        longest_gap=dict(
            seconds=round(length),
            from_s=round(begin - start),
            to_s=round(finish - start),
            steps=Counter(e["action"] for e in attempted),
            blockers=Counter(b["reason"] for e in blocked for b in e["blockers"]),
            outcomes=Counter(e["result"] for e in attempted).most_common(4),
            quests=blocked[-1]["quests"] if blocked else [],
        ),
    )


def distribution(values):
    ordered = sorted(values)
    if not ordered:
        return {"count": 0}
    return dict(
        count=len(ordered),
        maximum=ordered[-1],
        **{f"p{pct}": ordered[math.ceil(pct * len(ordered) / 100) - 1] for pct in (50, 95, 99)},
    )


def movement(rows):
    # A movement turn is itself an update, so measuring heartbeat-to-heartbeat
    # across turns (or standing still) would report artificial gaps.
    beats = [r for r in rows if r["kind"] == "heartbeat"]
    return dict(
        counts=Counter(r["kind"] for r in rows),
        heartbeat_interval_ms=distribution(r["gap_ms"] for r in beats),
        heartbeat_lateness_ms=distribution(r["late_ms"] for r in beats),
        moving_interval_ms=distribution(r["gap_ms"] for r in rows),
        client_over_1000ms=sum(r["client_gap_ms"] > 1000 for r in rows),
    )


def referee(log_path, actors, start, finish):
    """Read VMaNGOS UTC verdict lines including disconnect, never account details."""
    ids = {a["guid"]: a["name"] for a in actors}
    verdicts = Counter()
    affected = Counter()
    heartbeat = physical = 0
    with log_path.open(errors="replace") as log:
        for line in log:
            if "Cheat " not in line:
                continue
            m = re.search(r"guid (\d+), name (\w+),", line)
            if not m or ids.get(int(m[1])) != m[2]:
                continue
            stamp = datetime.fromisoformat(line[:19]).replace(tzinfo=UTC).timestamp()
            if not math.floor(start) <= stamp <= math.ceil(finish):
                continue
            items = line.split("Cheat ", 1)[1].split(",", 1)[0].split("/")
            kinds = {item.partition("(")[0] for item in items}
            verdicts.update(kinds)
            heartbeat += int("SkippedHeartbeats" in kinds)
            if kinds - {"Botting"}:
                physical += 1
                affected[m[2]] += 1
    return dict(
        heartbeat_lines=heartbeat,
        movement_lines=physical,
        by_character=affected,
        categories=verdicts,
    )


def report(path, server_log=None):
    log = list(rows(path / "fleet.jsonl"))
    by_kind = {row["kind"]: row for row in log}
    start = by_kind["start"]["t"]
    samples = [row for row in log if row["kind"] == "sample"]
    last = samples[-1]
    confirmed = by_kind.get("final", by_kind.get("checkpoint", by_kind["baseline"]))
    db = {row["name"]: row for row in confirmed["rows"]}
    rates = []
    cpu = elapsed = 0
    for row in samples:
        rates.append((row["cpu"] - cpu) / (row["elapsed"] - elapsed))
        cpu, elapsed = row["cpu"], row["elapsed"]
    cutoff = start + elapsed if "epoch" in by_kind["start"] else last["t"]
    actors = [
        per_character(path, start, cutoff, a, db[a["name"]], samples)
        for a in log
        if a["kind"] == "created"
    ]
    extra = {}
    created = [r for r in log if r["kind"] == "created"]
    if server_log is not None:
        extra["warnings"] = referee(server_log, created, created[0]["t"], log[-1]["t"] + 5)
    if "epoch" in by_kind["start"]:
        begin = by_kind["start"]["epoch"]
        end = begin + elapsed
        all_moves = []
        for actor in actors:
            moves = [
                r
                for r in rows(path / (actor["name"] + ".movement.jsonl"))
                if begin <= r["end_ns"] / 1e9 <= end
            ]
            actor["movement"] = movement(moves)
            all_moves.extend(moves)
        extra.update(
            processes=len({r["pid"] for r in created}),
            start_skew_ms=last["start_skew_ms"],
            max_elapsed=last["max_elapsed"],
            peak_pss_mib=last["peak_pss_kib"] / 1024,
            movement=movement(all_moves),
        )
    return dict(
        **extra,
        elapsed=elapsed,
        sample_count=len(samples),
        server_check=confirmed["kind"],
        server_check_s=round(confirmed["t"] - start),
        cpu_seconds=cpu,
        mean_cores=cpu / elapsed,
        p95_cores=sorted(rates)[math.ceil(0.95 * len(rates)) - 1],
        peak_mib=last["peak_kib"] / 1024,
        min_clients=min(len(r["live"]) for r in samples),
        runtime_events=Counter(r["kind"] for r in log),
        checkpoints=[
            dict(
                elapsed=round(row["t"] - start),
                levels=Counter(x["level"] for x in row["rows"]),
                rewards=sum(x["rewards"] for x in row["rows"]),
            )
            for row in log
            if row["kind"] in {"checkpoint", "final"}
        ],
        totals={
            k: sum(a[k] for a in actors) for k in ["deaths", "plans", "invalid", "model_calls"]
        },
        activity=sum((a["activity"] for a in actors), Counter()),
        blockers=sum((Counter(a["blockers"]["totals"]) for a in actors), Counter()),
        agents=actors,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path, help="Directory containing fleet.jsonl")
    parser.add_argument("--server-log", type=Path, help="VMaNGOS Anticheat.log in UTC")
    args = parser.parse_args()
    print(json.dumps(report(args.trial, args.server_log), indent=2))
