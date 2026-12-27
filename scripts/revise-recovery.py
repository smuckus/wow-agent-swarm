"""Freeze a recovery-only revision from recorded series before live comparison."""

import argparse
import json
from collections import Counter
from pathlib import Path

import httpx

from wowswarm.evaluation.rotation_trial import (
    check,
    complete,
    initial_messages,
    probe,
    profile,
    replace_recovery,
)

MODEL = "qwen3-coder:30b"


def evidence(path):
    rows = []
    for r in json.loads(path.read_text())["rounds"]:
        f = r["combat"]
        rows.append(
            dict(
                number=r["number"],
                start=r["start"],
                prepare=[a["command"] for a in r["prepare"]["actions"]],
                pull=r["pull"],
                opponent_level=f["level"],
                seconds=f["seconds"],
                combat_commands=Counter(a["command"] for a in f["trace"]),
                opponent_dead=f["dead"],
                end=r["end"],
                recover=[a["command"] for a in r.get("recover", {}).get("actions", [])],
            )
        )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("script", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("series", type=Path, nargs="+")
    args = parser.parse_args()
    raw = json.loads(args.profile.read_text())
    source = args.script.read_text()
    if probe(raw, source, cycle=True)["errors"]:
        parser.error("Expected a valid three-phase incumbent ending with recover")
    args.output.mkdir(parents=True, exist_ok=False)
    task = """Review your program's recorded series. Diagnose its performance using concrete
observations and revise only recover(s) to improve the outcome over consecutive fights.
The other two functions are frozen. Give your diagnosis as Python # comments before
the replacement function. Output only those comments and def recover(s)."""
    messages = [
        dict(
            role="system",
            content=initial_messages(raw, cycle=True)[0]["content"]
            + "\nFor this review return only the requested function and comments.",
        ),
        dict(
            role="user",
            content=json.dumps(
                dict(
                    character=profile(raw),
                    program=source,
                    series=[evidence(p) for p in args.series],
                ),
                separators=(",", ":"),
            )
            + "\n"
            + task,
        ),
    ]
    with httpx.Client(base_url="http://127.0.0.1:11434", timeout=240) as client:
        for i in range(1, 4):
            draft, response = complete(client, MODEL, messages)
            try:
                candidate = replace_recovery(source, draft)
                report = check(raw, candidate, cycle=True, edited="recover")
            except (SyntaxError, ValueError) as error:
                report = dict(errors=[str(error)])
            (args.output / f"draft-{i}.json").write_text(
                json.dumps(dict(messages=messages, response=response, report=report), indent=2)
            )
            print(response["prompt_eval_count"], draft, report["errors"], flush=True)
            if not report["errors"]:
                (args.output / f"{args.profile.stem}.candidate.txt").write_text(candidate)
                return
            messages = messages[:2] + [
                dict(role="assistant", content=draft),
                dict(
                    role="user",
                    content="Correct the validation errors. " + str(report["errors"]) + " " + task,
                ),
            ]
    raise SystemExit("No valid candidate")


if __name__ == "__main__":
    main()
