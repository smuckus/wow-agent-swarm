"""Author one offline encounter controller per model and replay later logged choices.

Usage: python scripts/encounter-script-trial.py AGENT_DIRECTORY NEW_OUTPUT_DIRECTORY
    --episode FIGHT_FILENAME --episode RETREAT_FILENAME --model qwen3:14b
"""

import argparse
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx

from wowswarm.evaluation.encounter_script import (
    CONTRACT,
    EncounterScript,
    diagnose,
    sequence,
    stress,
)


def evidence(episode):
    before = episode["observations_before_action"]
    char = before["character"]
    return dict(
        player={k: char[k] for k in ("level", "class", "health", "max_health", "mana")},
        attacker=[
            {k: x[k] for k in ("name", "level", "health", "max_health", "distance")}
            for x in before["nearby"]
            if x.get("target") == char["guid"]
        ],
        result=episode["failed_attempt"]["result"],
        history=[
            (c["at"], c["tactic"], c["context"]["health_fraction"], c["context"]["threat_count"])
            for c in episode["encounter"]["choices"]
        ],
    )


def review(source, report):
    try:
        results = stress(EncounterScript(source))
    except ValueError:
        return report
    report = [*report, f"{results['invalid']} illegal commands out of {results['cases']} cases."]
    seen = set()
    for error, state in results["examples"].items():
        condition = (error.split(",")[0], state["combat"], state["distance"] <= 5)
        if condition not in seen:
            report.append(f"{error} when {state}")
            seen.add(condition)
    report.append(
        "Check your priorities. Can you engage a healthy opponent at full player HP, "
        "decline a dangerous pull when badly wounded, use a ready special, finish a "
        "nearly defeated enemy and escape from lethal adds? s.enemy_hp belongs to the "
        "opponent. Your health fraction is s.hp / s.max_hp. Never issue shot without "
        "s.shot_ready, attack beyond five yards, or wait with neither attack active."
    )
    return report


def draft(client, model, episodes, output, previous=None):
    messages = [
        dict(role="system", content=CONTRACT),
        dict(
            role="user",
            content="Revise my entire encounter policy after these deaths. History is seconds, "
            "action, HP fraction, threats. " + json.dumps([evidence(e) for e in episodes]),
        ),
    ]
    request = messages
    for attempt in range(4 if previous else 1, 5):
        if attempt == 4:
            if previous:
                source = previous.read_text()
            request = messages + [
                dict(role="assistant", content=source),
                dict(
                    role="user",
                    content=(
                        "Final review. Correct your entire script based on these test results. "
                        "Return Python source only.\n" + "\n".join(review(source, diagnose(source)))
                    ),
                ),
            ]
        response = (
            client.post(
                "/api/chat",
                json=dict(
                    model=model,
                    messages=request,
                    stream=False,
                    think=False,
                    options=dict(num_ctx=8192, num_predict=2304, temperature=0, num_thread=8),
                    keep_alive="2m",
                ),
            )
            .raise_for_status()
            .json()
        )
        source = (
            response["message"]["content"]
            .strip()
            .removeprefix("```python")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
        report = diagnose(source)
        (output / f"draft-{attempt}.json").write_text(
            json.dumps(dict(messages=request, response=response, diagnostics=report), indent=2)
        )
        (output / f"draft-{attempt}.txt").write_text(source + "\n")
        request = messages + [
            dict(role="assistant", content=source),
            dict(
                role="user",
                content=(
                    "Review these sandbox checks and fix any errors.\n"
                    + "\n".join(report)
                    + "\nReturn the full corrected script with pull, combat, escape. "
                    "Guard each command by its preconditions. "
                    "Use only listed attributes, no indexing, break or arbitrary calls."
                ),
            ),
        ]
    return source


def death(option):
    return option.get("prediction", {}).get("mean", {}).get("death")


def recorded(scope, chosen, options):
    by_name = {o["name"]: o for o in options}
    selected = by_name[chosen] if chosen.startswith("fight@") else options[0]
    if scope == "defense" and not chosen.startswith("fight@"):
        selected = by_name["fight"]
    x = selected["inputs"]
    routes = []
    if scope == "escape":
        for i, option in enumerate(options):
            f = option["inputs"]
            routes.append(
                dict(
                    id=f"route{i}",
                    length=f["route_yards"],
                    gain=f["attacker_distance_gain"],
                    pressure=f["pull_pressure"],
                    exit_pressure=f["exit_pressure"],
                    detour=f["detour_fraction"],
                    climb=f["climb"],
                    death=death(option),
                )
            )
    # Compact decisions do not contain the spellbook or active swing state.
    # Evaluate the initial command with specials unavailable. Probe rotation separately.
    state = dict(
        combat=scope != "approach",
        escaping=scope == "escape",
        hp=x["health"],
        max_hp=x["max_health"],
        enemy_hp=x["target_hp"],
        level_delta=x["target_delta"],
        attackers=x["attackers"],
        nearby=x["hostile_count"],
        pack=x["target_pack"],
        distance=x["distance"],
        fight_death=death(selected) if not routes else None,
        retreat_death=death(by_name.get("retreat", {})),
        strike_ready=False,
        shot_ready=False,
        stone_ready=False,
        melee_on=False,
        shot_on=False,
    )
    return state, routes


def replay(db, after, script):
    query = """SELECT d.id,d.scope,d.chosen,d.details,t.labels FROM decisions d
       LEFT JOIN transitions t ON d.id=t.decision AND t.action IN ('skill:fight','skill:retreat')
       WHERE d.stamp>? AND d.scope IN ('approach','defense','escape') ORDER BY d.id"""
    for key, scope, chosen, raw, labels in db.execute(query, (after,)):
        options = json.loads(raw)["alternatives"]
        state, routes = recorded(scope, chosen, options)
        start = time.perf_counter_ns()
        try:
            action = script.decide(state, routes)
        except ValueError as exc:
            action = f"error: {exc}"
        elapsed = time.perf_counter_ns() - start
        # Future outcomes are for analysis only.
        outcome = json.loads(labels) if labels else {}
        original = next(
            (r["id"] for r, o in zip(routes, options, strict=False) if o["name"] == chosen), chosen
        )
        yield dict(
            id=key,
            scope=scope,
            original=original,
            result=action,
            state=state,
            routes=routes,
            historical_death=outcome.get("death"),
            historical_xp=outcome.get("xp"),
            ns=elapsed,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--revise", type=Path, help="Run only the final review on a saved draft")
    parser.add_argument("--episode", action="append", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--model")
    source.add_argument("--script", type=Path)
    args = parser.parse_args()
    files = [args.agent / "episodes" / name for name in args.episode]
    episodes = [json.loads(f.read_text()) for f in files]
    after = max(e["recorded_at"] for e in episodes)
    args.output.mkdir(parents=True, exist_ok=False)
    if args.script:
        program = args.script.read_text()
    else:
        with httpx.Client(base_url="http://127.0.0.1:11434", timeout=240) as client:
            program = draft(client, args.model, episodes, args.output, args.revise)
    print(*diagnose(program), sep="\n")
    try:
        script = EncounterScript(program)
    except ValueError as exc:
        parser.exit(1, f"Draft rejected: {exc}\n")
    checks = stress(script)
    (args.output / "stress.json").write_text(json.dumps(checks, indent=2))
    print("Illegal commands", checks["invalid"], "of", checks["cases"])
    trace = sequence(script)
    (args.output / "sequence.json").write_text(json.dumps(trace, indent=2))
    print("Sequence", [step["command"] for step in trace])
    path = (args.agent / "transitions.sqlite").resolve()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        rows = list(replay(db, after, script))
    (args.output / "held-out.json").write_text(json.dumps(rows, indent=2))
    print("Replayed", len(rows), "decisions")


if __name__ == "__main__":
    main()
