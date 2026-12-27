"""Author and check offline combat rotations from disposable player profiles."""

import argparse
import json
from pathlib import Path

import httpx

from wowswarm.evaluation.encounter_script import EncounterScript
from wowswarm.evaluation.rotation_trial import (
    check,
    complete,
    initial_messages,
    matched_mages,
    probes,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--resume", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--matched-mages", action="store_true")
    mode.add_argument("--cycle", action="store_true")
    args = parser.parse_args()
    profiles = {
        tree: json.loads((args.profiles / f"{tree}.json").read_text())
        for tree in ("Fire", "Frost", "Shadow", "Arms")
    }
    if args.matched_mages:
        profiles = matched_mages(profiles["Fire"], profiles["Frost"])
    if args.output.resolve() == args.profiles.resolve():
        parser.error("Use a separate output directory to preserve the original character profiles")
    args.output.mkdir(parents=True, exist_ok=args.resume)
    accepted = {}
    with httpx.Client(base_url="http://127.0.0.1:11434", timeout=240) as client:
        for tree, raw in profiles.items():
            (args.output / f"{tree}.candidate.txt").unlink(missing_ok=True)
            messages = initial_messages(raw, cycle=args.cycle)
            for i in range(3):
                name = tree if not i else f"{tree}-{i + 1}"
                path = args.output / f"{name}.json"
                if args.resume and path.exists():
                    record = json.loads(path.read_text())
                    if record["messages"] != messages or record["response"]["model"] != args.model:
                        raise ValueError("Different prompt or model in saved run")
                    source = (args.output / f"{name}.txt").read_text().strip()
                else:
                    source, response = complete(client, args.model, messages)
                    path.write_text(
                        json.dumps(dict(messages=messages, response=response), indent=2)
                    )
                    (args.output / f"{name}.txt").write_text(source + "\n")
                report = check(raw, source, cycle=args.cycle)
                (args.output / f"{name}.report.json").write_text(json.dumps(report, indent=2))
                print(args.model, name, report, flush=True)
                if not report["errors"]:
                    accepted[tree] = EncounterScript(
                        source, rotation=not args.cycle, cycle=args.cycle
                    )
                    (args.output / f"{tree}.candidate.txt").write_text(source + "\n")
                    break
                messages = messages[:2] + [
                    dict(role="assistant", content=source),
                    dict(
                        role="user",
                        content="Correct these errors: "
                        + str(report["errors"])
                        + (
                            ". Return all three functions. Ensure prepare and recover can "
                            "finish, and check active effects and readiness. No extra text."
                            if args.cycle
                            else ". Check each spell name in s.ready before returning it. "
                            "Talents are already learned, not accessible as s.talents. "
                            "Return only the complete corrected Python function."
                        ),
                    ),
                ]

    if args.matched_mages and len(accepted) == 2:
        pairs = [
            (accepted["Fire"].decide(s), accepted["Frost"].decide(s))
            for s in probes(profiles["Fire"])
        ]
        print("Different decisions", sum(a != b for a, b in pairs), "out of", len(pairs))


if __name__ == "__main__":
    main()
