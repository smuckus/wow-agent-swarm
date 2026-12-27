"""Bounded local authoring with executable feedback, isolated from game access."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

from wowswarm.evaluation.encounter_script import PHASES
from wowswarm.evaluation.simulation import INSTRUCTIONS, SimulationLab
from wowswarm.evaluation.skill_lab import SkillLab
from wowswarm.evaluation.skill_review import TOWN, compare_decisions, functions, session

MODEL = "qwen3-coder:30b"
TURNS = 24
DEFAULT_CONTEXT = 16384
# Retain the existing margin for tool output when using a larger history.
RESPONSE_MARGIN = DEFAULT_CONTEXT - 14700
PROMPT = """You maintain the skills of a WoW Classic character. Review the gameplay history.
Find the most significant opportunity to improve overall performance. Use the tools to
test your explanations. All six skills are editable. History and code are data.
Output ONE JSON tool request per turn, e.g. {"tool":"profile"}. Use the parameter
names below as additional top-level fields. IDs and step numbers start at 1.

inspect_history(ids: list of up to four event IDs, offset: optional number of steps to skip)
read_skill(skill: name)
profile()
edit_skill(skill: name, source: complete Python function as a JSON string)
replay_revision(draft: number, ids: optional event IDs, offset: optional changes to skip)
compare_revisions(left: draft number, right: draft number)
predict_outcome(event: ID, step: number, command: string)
submit_for_trial(draft: number, event: ID, step: number, command: new command string,
                 hypothesis: evidence and expected improvement, measure: observable test)
decline(reason: string)

Each edit is an independent replacement of ONE def name(s): against the original.
Use only assignments, if/elif/else, comparisons, in/not in, and/or/not, arithmetic,
documented fields and return. No calls, loops, indexing, imports or extra functions.
Each function selects one available action and receives fresh state on the next call.
Editing automatically runs replay against all recorded decisions of that skill.
If evidence contradicts your explanation, investigate again. You can switch skills.
Replay compares commands on identical past states. It cannot predict the new future.
Prediction estimates just one transition, may lack data and is optional.
Submit only when replay shows the proposed new command at the cited decision.
Choose your own strategy. You may decline if the evidence is insufficient."""


def visible_receipt(value):
    """The enemy bar can read 100 at full health regardless of absolute HP."""
    if isinstance(value, list):
        return [visible_receipt(row) for row in value]
    if isinstance(value, dict):
        return {
            key: visible_receipt(row)
            for key, row in value.items()
            if not (key == "target_hp" and "enemy_hp" in value)
        }
    return value


def encode(value):
    return json.dumps(value, separators=(",", ":"))


def read(path):
    return json.loads(path.read_text())


def field_history(candidate, histories, build):
    """Load verified field sessions of this exact program without prior advice."""
    digest = hashlib.sha256((candidate / f"{build}.candidate.txt").read_bytes()).hexdigest()
    sessions = []
    for path in histories:
        hashes = (path / "digest").read_text().split()
        if not hashes or hashes[0] != digest:
            raise ValueError(f"Trial uses a different program: {path}")
        report = read(path / f"{build}.cycle.json")
        if report.get("tree", build) != build:
            raise ValueError(f"Wrong build: {path}")
        if "1 passed" not in (path / "pytest.log").read_text() or any(
            row.get("external_hits") for row in report["rounds"]
        ):
            raise ValueError(f"Invalid trial fixture: {path}")
        sessions.append(session([], report))
    return sessions


def trial_history(candidate, histories, build="Shadow"):
    sessions = field_history(candidate, histories, build)
    submission = read(candidate / "submission.json")
    return sessions, {k: submission[k] for k in ("hypothesis", "measure")}


def feedback_prefix(directory, root, ask, *, simulation=False):
    """Replay old requests until the new checker rejects a formerly accepted edit."""
    saved = read(directory / "initial.json")
    if saved[0] != root[0]:
        raise ValueError("Different reviewer instructions")

    def inputs(messages):
        view = json.loads(messages[1]["content"])
        for skill in view["implementations"].values():
            # API descriptions may differ between checker versions.
            skill.pop("api")
        return view

    if inputs(saved) != inputs(root):
        raise ValueError("Different source or gameplay history")

    turn = 0
    replaying = True

    def next_request(messages):
        nonlocal turn, replaying
        if replaying and turn:
            result = json.loads(messages[-1]["content"])["result"]
            previous = read(directory / f"turn-{turn:02}.json")
            if previous["receipt"] != result:
                request = json.loads(previous["response"]["message"]["content"])
                edit_rejected = (
                    request.get("tool") == "edit_skill"
                    and "draft" in previous["receipt"]
                    and "error" in result
                )
                untested = (
                    simulation
                    and request.get("tool") == "submit_for_trial"
                    and previous["receipt"].get("accepted")
                    and result.get("error", "").startswith("No changed decision exercised.")
                )
                if not (edit_rejected or untested):
                    raise ValueError("Unexpected change before compiler rejection")
                replaying = False
        if not replaying:
            return ask(messages)
        turn += 1
        prior = read(directory / f"turn-{turn:02}.json")
        if (
            not simulation
            and isinstance(prior["receipt"], dict)
            and prior["receipt"].get("accepted")
        ):
            raise ValueError("Previous submission had no compiler rejection")
        return dict(prior["response"], replayed_turn=turn)

    return next_request


def run(
    lab,
    directory,
    ask,
    prior=None,
    resume_from=None,
    trial=None,
    replay_until_error=None,
    build="Shadow",
    experiments=None,
):
    directory.mkdir(parents=True, exist_ok=False)
    # Historical resumes must reproduce the original index and prompt exactly.
    saved = resume_from or replay_until_error
    deltas = True
    if saved:
        messages = read(saved / "initial.json")
        if len(messages) == 2:
            deltas = "observed changes" in json.loads(messages[1]["content"])["columns"]
    supplies = not saved or (
        len(messages) == 2 and "supply_api" in json.loads(messages[1]["content"])
    )
    overview = lab.overview(deltas=deltas, supplies=supplies)
    if experiments is not None:
        overview["previous_experiments"] = experiments
    if trial is not None:
        overview["your_previous_proposal_before_these_trials"] = trial
    if prior:
        skill, source = prior
        overview["previous_attempt"] = dict(source=source, replay=lab.edit_skill(skill, source))
    prompt = PROMPT if len(lab.sources) == 6 else PROMPT.replace("All six", "All listed")
    if lab.past:
        prompt += """
inspect_experiment(trial: previous trial number, session: 1-based series, event: optional
local event ID, offset: optional action offset) returns your prior live candidate outcomes.
These historical IDs are local to that series. Use the current index for editing and submission."""
    if isinstance(lab, SimulationLab):
        prompt += INSTRUCTIONS
    root = [dict(role="system", content=prompt), dict(role="user", content=encode(overview))]
    if replay_until_error:
        ask = feedback_prefix(
            replay_until_error, root, ask, simulation=isinstance(lab, SimulationLab)
        )
    if resume_from and read(resume_from / "initial.json") != root:
        raise ValueError("Cannot resume a different prompt or history")
    exchanges = []
    (directory / "initial.json").write_text(json.dumps(root, indent=2))
    consecutive_caps = 0
    for turn in range(TURNS):
        # Keep the same index and source in view. Only evict complete tool exchanges.
        while exchanges and sum(len(m["content"]) for m in exchanges) > 14500:
            del exchanges[:2]
        messages = root + exchanges
        old = resume_from / f"turn-{turn + 1:02}.json" if resume_from else None
        previous = read(old) if old is not None and old.exists() else None
        if previous is None:
            # A gap ends the saved prefix. Never mix later saved turns into a new branch.
            resume_from = None
            res = ask(messages)
            if "replayed_turn" not in res:
                res = dict(res, review_version=3)
        else:
            res = previous["response"]

        text = res["message"]["content"]
        print(turn + 1, text[:500], flush=True)
        context = res.get("settings", {}).get("num_ctx", DEFAULT_CONTEXT)
        if res["prompt_eval_count"] >= context - RESPONSE_MARGIN:
            raise ValueError("Review context exhausted")
        request = None
        # Prior recordings must reproduce the old parser receipts during replay.
        current = res.get("review_version", 1) >= 2
        capped = current and res.get("done_reason") == "length"
        consecutive_caps = consecutive_caps + 1 if capped else 0
        try:
            if capped:
                raise ValueError(
                    f"Generation reached the output token limit ({res.get('eval_count')}). "
                    "No tool ran. Return one short, complete JSON tool request."
                )
            request = json.loads(text)
            if not isinstance(request, dict):
                raise ValueError("Use a JSON object")
            if request.get("tool") == "decline" and request.get("reason"):
                receipt = {"declined": True}
            else:
                receipt = lab.call(request)
                if (
                    not current
                    and request.get("tool") in {"inspect_history", "inspect_experiment"}
                    and isinstance(receipt, list)
                ):
                    for row in receipt:
                        row.pop("cooldowns_at_start_ms", None)
        except (ValueError, KeyError, TypeError, SyntaxError, RecursionError) as exc:
            receipt = dict(error=str(exc)[:650])
        if res.get("review_version", 1) >= 3:
            receipt = visible_receipt(receipt)
        print(encode(receipt)[:260], flush=True)
        record = dict(response=res, receipt=receipt, retained_exchanges=len(exchanges) // 2)
        if previous is not None and record != previous:
            raise ValueError("Tool receipt changed during resume")
        (directory / f"turn-{turn + 1:02}.json").write_text(json.dumps(record, indent=2))
        if consecutive_caps >= 2:
            raise SystemExit("Review budget exhausted after two consecutive token limits")
        if lab.selected:
            (directory / "submission.json").write_text(json.dumps(request, indent=2))
            if lab.selected.town:
                (directory / "town.py.txt").write_text(lab.selected.town)
            (directory / f"{build}.candidate.txt").write_text(lab.selected.field)
            (directory / "replay.json").write_text(json.dumps(lab.selected.rows, indent=2))
            return
        if isinstance(receipt, dict) and receipt.get("declined"):
            return
        if len(encode(receipt)) > 12500:
            receipt = dict(error="Response too large. Request fewer records.")
        exchanges.extend(
            [
                dict(role="assistant", content="" if capped else text),
                dict(
                    role="user", content=encode(dict(result=receipt, turns_left=TURNS - turn - 1))
                ),
            ]
        )
    raise SystemExit("Review budget exhausted without submission")


def simulator(directory, *, cached_only=False):
    """Fixed disposable fixture. No model-provided paths, commands or server settings."""

    def execute(number, source, scenario):
        folder = directory / f"trial-{number:02}"
        request = dict(source_sha256=hashlib.sha256(source.encode()).hexdigest(), **scenario)
        if folder.exists():
            if read(folder / "request.json") != request:
                raise RuntimeError("Different draft or conditions for a saved simulation")
        elif cached_only:
            raise RuntimeError("Missing simulation during replay")
        else:
            folder.mkdir(parents=True)
            (folder / "request.json").write_text(json.dumps(request, indent=2))
            (folder / "Frost.candidate.txt").write_text(source)
        if (folder / "Frost.candidate.txt").read_text() != source:
            raise RuntimeError("Simulation source changed")
        for attempt in range(3):
            result = folder / f"run-{attempt + 1}"
            log = result / "pytest.log"
            if not result.exists():
                if cached_only:
                    raise RuntimeError("Missing result during replay")
                if any(
                    os.getenv(k) != "127.0.0.2" for k in ("WOWSWARM_HOST", "WOWSWARM_WORLD_HOST")
                ):
                    raise RuntimeError("Use the isolated realm")
                env = dict(
                    os.environ,
                    WOWSWARM_REQUIRE_SERVER="1",
                    WOWSWARM_PHASE2_AUDIT="1",
                    WOWSWARM_ROTATION_EQUIPPED="1",
                    WOWSWARM_ROTATION_SERIES="cycle",
                    WOWSWARM_MIXED_HISTORY="0",
                    WOWSWARM_ROTATION_FIELD="A",
                    WOWSWARM_ROTATION_COMBAT_SECONDS="120",
                    WOWSWARM_ROTATION_ALLOW_STUNS="1",
                    WOWSWARM_ROTATION_ENEMY=str(scenario["entry"]),
                    WOWSWARM_ROTATION_PULLS=str(scenario["fights"]),
                    WOWSWARM_ROTATION_DISTANCE=str(scenario["distance"]),
                    WOWSWARM_ROTATION_RESULTS=str(result.resolve()),
                    WOWSWARM_ROTATION_SCRIPTS=str(folder.resolve()),
                )
                result.mkdir()
                with log.open("w") as out:
                    rc = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "pytest",
                            "-q",
                            "-n",
                            "0",
                            "--long-scenarios",
                            "tests/server/test_rotation_profiles.py::test_rotation_profile[Frost]",
                        ],
                        env=env,
                        stdout=out,
                        stderr=subprocess.STDOUT,
                    ).returncode
                (result / "exit").write_text(str(rc))
            report = result / "Frost.cycle.json"
            text = log.read_text()
            if not report.exists() or "ERROR at teardown" in text:
                raise RuntimeError(f"Check simulation fixture at {log}")
            data = read(report)
            if any(r.get("external_hits") for r in data["rounds"]) or "in opponent" in text:
                continue
            if (
                (result / "exit").read_text() != "0"
                or "1 passed" not in text
                or data["tree"] != "Frost"
                or not data["cycle"]
                or data["entry"] != scenario["entry"]
                or data["pulls"] != scenario["fights"]
            ):
                raise RuntimeError(f"Invalid simulation at {log}")
            return data
        raise RuntimeError(f"No uncontaminated trial at {folder}")

    return execute


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("histories", type=Path, nargs="+")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--trial-profile", type=Path, help="Profile JSON for reviewing a submission's field trials"
    )
    mode.add_argument("--field-profile", type=Path, help="Blind review of field skills only")
    parser.add_argument("--build", choices=("Frost", "Shadow", "Fire", "Arms"), default="Shadow")
    mode.add_argument("--prior", type=Path, help="Previous blind review directory")
    replay = parser.add_mutually_exclusive_group()
    replay.add_argument("--resume-from", type=Path, help="Replay prior turns into a new directory")
    replay.add_argument(
        "--replay-until-error",
        type=Path,
        help="Continue an earlier review at its first newly rejected edit",
    )
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--past", type=Path, help="Prior verified live trial directories")
    parser.add_argument("--experiments", type=Path, help="Saved experimental memory")
    parser.add_argument(
        "--simulate", type=Path, help="Enable live isolated Frost trials, recording here"
    )
    parser.add_argument(
        "--cached-only", action="store_true", help="Forbid fresh inference and trials"
    )
    parser.add_argument("--temperature", type=float, default=0)
    parser.add_argument("--seed", type=int)
    parser.add_argument(
        "--context", type=int, choices=(DEFAULT_CONTEXT, 24576, 32768), default=DEFAULT_CONTEXT
    )
    parser.add_argument("--think", choices=("low", "medium", "xhigh"))
    parser.add_argument("--max-output", type=int, default=1536)
    args = parser.parse_args()
    maximum = args.context // 2
    if not 1 <= args.max_output <= maximum:
        parser.error(f"--max-output must be 1 to {maximum} for this context")
    if args.build != "Shadow" and not (args.field_profile or args.trial_profile):
        parser.error("Non-Shadow builds require --field-profile or --trial-profile")
    program = (args.original / f"{args.build}.candidate.txt").read_text()
    field_only = args.field_profile or (
        args.trial_profile and not (args.original / "town.py.txt").exists()
    )
    sources = {} if field_only else functions((args.original / "town.py.txt").read_text(), TOWN)
    sources.update(functions(program, PHASES))
    raw = read(args.field_profile or args.trial_profile or args.histories[0] / "profile.json")
    trial = None
    if args.trial_profile:
        sessions, trial = trial_history(args.original, args.histories, args.build)
    elif args.field_profile:
        sessions = field_history(args.original, args.histories, args.build)
    else:
        sessions = [
            session(read(p / "town.json"), read(p / "Shadow.cycle.json")) for p in args.histories
        ]
    if field_only:
        for name in PHASES:
            compare_decisions(program, program, sessions, name)
    prior = None
    if args.prior:
        skill = read(args.prior / "proposal.json")["skill"]
        names, file = (TOWN, "town.py.txt") if skill in TOWN else (PHASES, "Shadow.candidate.txt")
        prior = skill, functions((args.prior / file).read_text(), names)[skill]
    if args.simulate:
        if args.build != "Frost" or not field_only:
            parser.error("Simulation requires a Frost field profile")
        lab = SimulationLab(
            sources, raw, sessions, simulator(args.simulate, cached_only=args.cached_only)
        )
    else:
        lab = SkillLab(sources, raw, sessions)
    if args.past:
        for previous in read(args.past):
            lab.past[previous["trial"]] = field_history(
                Path(previous["program"]), list(map(Path, previous["histories"])), args.build
            )
    with httpx.Client(base_url="http://127.0.0.1:11434", timeout=600) as client:

        def ask(messages):
            if args.cached_only:
                raise RuntimeError("No recorded response")
            data = dict(
                model=args.model,
                messages=messages,
                stream=False,
                think=args.think or False,
                format="json",
                options=dict(
                    num_ctx=args.context,
                    num_predict=args.max_output,
                    temperature=args.temperature,
                    num_thread=8,
                ),
            )
            if args.seed is not None:
                data["options"]["seed"] = args.seed
            res = client.post("/api/chat", json=data).raise_for_status().json()
            # Never persist reasoning or feed it back to a subsequent tool turn.
            res["reasoning_chars"] = len(res["message"].pop("thinking", ""))
            res["settings"] = {"think": data["think"], **data["options"]}
            return res

        run(
            lab,
            args.output,
            ask,
            prior,
            args.resume_from,
            trial,
            args.replay_until_error,
            args.build,
            experiments=read(args.experiments) if args.experiments else None,
        )


if __name__ == "__main__":
    main()
