#!/usr/bin/env python3
"""Investigate fleet stalls without sending any advice to the game."""

import argparse
import asyncio
import json
from functools import partial
from pathlib import Path

from wowswarm.evaluation.consultation import Evidence, consultation_rounds, investigate
from wowswarm.evaluation.quest_baseline import (
    DIALOG_OPTION_SKILL,
    MAP_SEARCH_SPEC,
    SCENARIO_SKILLS,
    SKILL_SPECS,
    SURVEY_SPEC,
    VENDOR_SKILLS,
)

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("trial", type=Path)
parser.add_argument("agent")
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument("--rank", type=int, help="Replay by duration, 1 = longest")
mode.add_argument("--live", action="store_true", help="Investigate current stall")
parser.add_argument("--model", default="qwen3.8:27b")
parser.add_argument("--host", default="http://127.0.0.1:11434")
parser.add_argument("--dashboard", help="Send short updates to this OBS overlay server")
parser.add_argument(
    "--deep",
    action="store_true",
    help="Recheck the first answer with five additional reads and a larger generation budget",
)
parser.add_argument(
    "--also",
    nargs=2,
    metavar=("AGENT", "RANK"),
    action="append",
    default=[],
    help="Add another recorded case, emitting one JSON line per pass",
)
args = parser.parse_args()
if args.live and args.also:
    parser.error("--also requires --rank")
specs = dict(
    SKILL_SPECS,
    **{
        k: SCENARIO_SKILLS[k]
        for k in (*VENDOR_SKILLS, DIALOG_OPTION_SKILL, "open_trainer", "train", "recover_corpse")
    },
    map_search=dict(
        MAP_SEARCH_SPEC, description="Search new ground for an unseen target, using past scans."
    ),
    survey=SURVEY_SPEC,
)


async def main():
    cases = [Evidence(args.trial, args.agent, args.rank, specs)]
    cases.extend(Evidence(args.trial, name, int(rank), specs) for name, rank in args.also)
    run = partial(investigate, model=args.model, host=args.host, dashboard=args.dashboard)
    if not args.deep and not args.also:
        print(json.dumps(await run(cases[0]), indent=2))
        return
    failed = False
    async for row in consultation_rounds(cases, run, deep=args.deep):
        print(json.dumps(row), flush=True)
        failed |= "error" in row["result"]
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
