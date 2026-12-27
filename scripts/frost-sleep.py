"""Run blind, isolated play/sleep trials with a durable agent and fresh field replicas."""

import argparse
import asyncio
import fcntl
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from wowswarm.evaluation.encounter_script import PHASES
from wowswarm.evaluation.frost_trials import (
    PROGRAM,
    SITES,
    digest,
    entry,
    live,
    paired,
    paths,
    promote,
    read,
    require_isolation,
    review,
    score,
    summarize,
    verify,
    write,
)
from wowswarm.evaluation.rotation_trial import check
from wowswarm.evaluation.skill_review import compare_decisions, session
from wowswarm.runtime.dream_cycle import DreamFleet
from wowswarm.runtime.dream_trials import DreamTrials


def play(root, arm, program):
    with ThreadPoolExecutor(len(SITES)) as pool:
        list(pool.map(lambda site: live(root, site, arm, program), SITES))
    return verify(root, arm, program)


def exposure(candidate, incumbent, reports):
    """Require a change on the observations actually reached while running the candidate."""
    sessions = [session([], report) for report in reports]
    return {
        skill: sum(
            row["original"] != row["revision"]
            for row in compare_decisions(candidate, incumbent, sessions, skill)
        )
        for skill in PHASES
    }


async def unload():
    async with httpx.AsyncClient(base_url="http://127.0.0.1:11434", timeout=120) as client:
        model = "qwen3.8:27b"
        response = await client.post("/api/generate", json=dict(model=model, keep_alive=0))
        response.raise_for_status()
        for _ in range(60):
            models = (await client.get("/api/ps")).raise_for_status().json()["models"]
            if not any(m["model"] == model for m in models):
                return
            await asyncio.sleep(0.5)
        raise RuntimeError("Dreamer still loaded")


async def cycle(output, trials, number, parent, history, memory, past):
    label = f"sleep-{number:02}"
    root = output / label
    root.mkdir(exist_ok=True)
    previous = trials.result(label)
    if previous:
        previous.pop("verdict")
        previous.pop("changed_decisions")
        write(root / "result.json", previous)
        return
    trace = read(root / "trace.json") if (root / "trace.json").exists() else []

    def log(phase):
        trace.append(dict(phase=phase, at=time.time()))
        print(time.ctime(), label, phase, flush=True)
        write(root / "trace.json", trace)

    before_reports = None

    async def sleep():
        nonlocal before_reports
        # verify includes teardown and account audit, before any reviewer request.
        before_reports, _ = verify(*history, parent)
        log("asleep")

    async def propose(source):
        if (parent / PROGRAM).read_text() != source:
            raise ValueError("History disagrees with library")
        log("review")
        candidate = await asyncio.to_thread(
            review,
            root,
            parent,
            paths(*history),
            memory,
            38100 + number,
            output / "Frost.json",
            past=past,
        )
        return (candidate / PROGRAM).read_text() if candidate else None

    async def finish():
        await unload()
        log("unloaded")

    async def wake():
        # Reopen persisted state. Only the library's selected artifact can be dispatched.
        ref, source = trials.current()
        path = root / "wake"
        path.mkdir(exist_ok=True)
        if (root / "live").exists() and (path / PROGRAM).read_text() != source:
            raise ValueError("Changed resume program")
        (path / PROGRAM).write_text(source)
        write(root / "dispatch.json", dict(revision=ref.revision, program=digest(path)))
        log("awake")

    async def warn(*args):
        pass  # No free-roaming client at a series boundary.

    result = await trials.sleep(
        label, DreamFleet(sleep, finish, wake, warn), propose, start=int(time.time()), seconds=7200
    )
    if result != {"Frost": "reviewed"}:
        raise RuntimeError(result)
    selected = root / "wake"
    ref = trials.library.trial_for_episode(label)
    if ref:
        if trials.current()[0] != ref or digest(selected) != digest(root / "review"):
            raise ValueError("Unexpected pending revision")
        write(selected / "submission.json", read(root / "review" / "submission.json"))
    reports, count = await asyncio.to_thread(play, root, "awake", selected)
    for a, b in zip(before_reports, reports, strict=True):
        if a["site"] != b["site"] or a["rounds"][0]["start"] != b["rounds"][0]["start"]:
            raise ValueError("Unmatched initial states")
    before, after = list(map(score, before_reports)), list(map(score, reports))
    write(root / "scores.json", dict(parent=before, revision=after, verified_commands=count))
    if ref:
        record = entry(number, parent, selected, before, after, False)
        changed = exposure(
            (selected / PROGRAM).read_text(), (parent / PROGRAM).read_text(), reports
        )
        record.update(
            measure=read(selected / "submission.json")["measure"][:500],
            changed=changed,
            sites=[[b["kills"], a["kills"]] for b, a in zip(before, after, strict=True)],
        )
        status = trials.conclude(
            label,
            ref,
            changed=sum(changed.values()),
            improved=promote(before, after),
            comparison={k: v for k, v in record.items() if k != "promoted"},
        )
        record.update(status=status, promoted=status == "accepted")
    else:
        record = dict(
            trial=number,
            status="no submission",
            before=summarize(before),
            after=summarize(after),
            promoted=False,
        )
    log(record["status"])
    write(root / "result.json", record)
    print(record, flush=True)


async def main(output, cycles):
    require_isolation()
    baseline = output / "baseline"
    profile = read(output / "Frost.json")

    def validate(source):
        errors = check(profile, source, cycle=True)["errors"]
        if errors:
            raise ValueError(errors)

    initial = (baseline / PROGRAM).read_text()
    trials = DreamTrials(output / "skills.sqlite", "Frost", initial, validate)
    play(baseline, "initial", baseline)
    parent, history = baseline, (baseline, "initial")
    memory, past = [], []
    last = None
    for number in range(1, cycles + 1):
        root = output / f"sleep-{number:02}"
        if not (root / "result.json").exists():
            await cycle(output, trials, number, parent, history, memory, past)
        result = read(root / "result.json")
        memory.append(result)
        candidate = root / "wake"
        past.append(
            dict(
                trial=number, program=str(candidate), histories=list(map(str, paths(root, "awake")))
            )
        )
        if result["status"] != "no submission":
            last = candidate
        if result["promoted"] or result["status"] == "no submission":
            parent, history = candidate, (root, "awake")
    if trials.current()[1] != (parent / PROGRAM).read_text():
        raise ValueError("Selection and journal disagree")
    selected = parent if digest(parent) != digest(baseline) else last
    if selected:
        _, a, b = paired(output / "validation", baseline, lambda: selected, 1)
        write(
            output / "validation.json",
            dict(
                original=summarize(a),
                tested=summarize(b),
                released=digest(parent),
                tested_digest=digest(selected),
            ),
        )
        print(read(output / "validation.json"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cycles", type=int, choices=range(1, 4), default=3)
    args = parser.parse_args()
    with (args.output / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_NB | fcntl.LOCK_EX)
        asyncio.run(main(args.output.resolve(), args.cycles))
