"""Run the preregistered paired experiment on an isolated realm, resumable between trials."""

import argparse
import difflib
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from wowswarm.evaluation.encounter_script import PHASES
from wowswarm.evaluation.skill_review import compare_decisions, functions, session, unchanged

SITES = dict(zip("ABCDEF", (2559, 2559, 1150, 1150, 2248, 2248), strict=True))
PROGRAM = "Frost.candidate.txt"
REPORT = "Frost.cycle.json"


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def digest(program):
    return hashlib.sha256((program / PROGRAM).read_bytes()).hexdigest()


def paths(root, arm):
    return [root / "live" / f"{entry}-{site}-{arm}" for site, entry in SITES.items()]


def score(report):
    rounds = report["rounds"]
    kills = sum(bool(r.get("combat", {}).get("alive") and r["combat"]["dead"]) for r in rounds)
    died = any(not r["combat"]["alive"] for r in rounds if "combat" in r)
    return dict(kills=kills, death=died, complete=kills == 6, seconds=report["seconds"])


def summarize(sites):
    kills = sum(s["kills"] for s in sites)
    seconds = round(sum(s["seconds"] for s in sites), 2)
    deaths = sum(s["death"] for s in sites)
    complete = sum(s["complete"] for s in sites)
    return dict(
        kills=kills,
        deaths=deaths,
        complete=complete,
        stalled=len(sites) - complete - deaths,
        seconds=seconds,
        kills_per_min=round(60 * kills / seconds, 4),
    )


def promote(parent, revision):
    a, b = summarize(parent), summarize(revision)
    if any(b[k] > a[k] for k in ("deaths", "stalled")) or any(
        b[k] < a[k] for k in ("complete", "kills")
    ):
        return False
    if b["complete"] > a["complete"]:
        return True
    pairs = list(zip(parent, revision, strict=True))
    if b["kills"] >= a["kills"] + 2:
        return sum((y["kills"] > x["kills"]) - (y["kills"] < x["kills"]) for x, y in pairs) > 0
    return (
        b["kills"] == a["kills"]
        and b["kills"] > 0
        and a["seconds"] >= 1.05 * b["seconds"]
        and sum(y["kills"] * x["seconds"] > x["kills"] * y["seconds"] for x, y in pairs) >= 4
    )


def entry(label, parent, revision, before, after, accepted):
    original, proposed = (functions((d / PROGRAM).read_text(), PHASES) for d in [parent, revision])
    (skill,) = [k for k in PHASES if not unchanged(original[k], proposed[k])]
    diff = difflib.unified_diff(original[skill].splitlines(), proposed[skill].splitlines(), n=0)
    delta = "\n".join(list(diff)[2:])
    data = dict(
        trial=label,
        incumbent=digest(parent)[:12],
        candidate=digest(revision)[:12],
        skill=skill,
        patch=delta[:650],
        before=summarize(before),
        after=summarize(after),
        promoted=accepted,
    )
    if isinstance(label, int):
        data["hypothesis"] = read(revision / "submission.json")["hypothesis"][:400]
    return data


def validate(path, program, enemy):
    if "1 passed" not in (path / "pytest.log").read_text():
        raise ValueError(f"Invalid fixture {path}")
    if (path / "digest").read_text().split()[0] != digest(program):
        raise ValueError(f"Different program {path}")
    d = read(path / REPORT)
    if d["tree"] != "Frost" or d["pulls"] != 6 or not d["cycle"] or d["entry"] != enemy:
        raise ValueError(f"Unexpected series {path}")
    for r in d["rounds"]:
        if r.get("external_hits"):
            raise ValueError(f"Outside attacks {path}")
        c = r.get("combat")
        if c and (not c["allow_stuns"] or c["limit_seconds"] != 120):
            raise ValueError(f"Unexpected combat settings {path}")
    return d


def verify(root, arm, program):
    reports = [
        validate(p, program, enemy)
        for p, enemy in zip(paths(root, arm), SITES.values(), strict=True)
    ]
    source = (program / PROGRAM).read_text()
    sessions = [session([], d) for d in reports]
    count = sum(len(compare_decisions(source, source, sessions, name)) for name in PHASES)
    return reports, count


def initial(base):
    parent = base / "second" / "review"
    memory = []
    for label in ("third", "deltas"):
        root = base / label
        revision = root / "review"
        a, _ = verify(root, "parent", parent)
        b, _ = verify(root, "revision", revision)
        memory.append(
            entry(label, parent, revision, list(map(score, a)), list(map(score, b)), False)
        )
    return parent, paths(base / "deltas", "parent"), memory


def review(root, parent, history, memory, seed, profile):
    root.mkdir(exist_ok=True, parents=True)
    dst = root / "review"
    experiments = dict(current_program=digest(parent)[:12], trials=memory)
    path = root / "memory.json"
    if path.exists() and read(path) != experiments:
        raise ValueError(f"Different experimental memory at {root}")
    write(path, experiments)
    args = [
        sys.executable,
        "-u",
        "scripts/interactive-review.py",
        str(parent),
        str(dst),
        *map(str, history),
        "--field-profile",
        str(profile),
        "--build",
        "Frost",
        "--model",
        "qwen3.8:27b",
        "--context",
        "32768",
        "--max-output",
        "16384",
        "--think",
        "xhigh",
        "--temperature",
        "0.35",
        "--seed",
        str(seed),
        "--experiments",
        str(path),
    ]
    if (dst / PROGRAM).exists():
        return dst
    if (root / "no-submission.json").exists():
        return None
    if dst.exists():
        prefix = root / f"interrupted-{time.time_ns()}"
        dst.rename(prefix)
        args.extend(["--resume-from", str(prefix)])
    with (root / "review.log").open("w") as log:
        proc = subprocess.run(args, stdout=log, stderr=subprocess.STDOUT)
    if proc.returncode and "Review budget exhausted" not in (root / "review.log").read_text():
        raise RuntimeError(f"See {root}/review.log")
    if not (dst / PROGRAM).exists():
        write(
            root / "no-submission.json", dict(seed=seed, turns=len(list(dst.glob("turn-*.json"))))
        )
        return None
    return dst


def live(root, site, arm, program):
    enemy = SITES[site]
    path = root / "live" / f"{enemy}-{site}-{arm}"
    for attempt in range(3):
        if (
            path.exists()
            and (path / "pytest.log").exists()
            and "1 passed" in (path / "pytest.log").read_text()
        ):
            validate(path, program, enemy)
            return
        if path.exists():
            # An infrastructure failure is not a gameplay loss. Never retry a
            # valid death, unfinished combat or failure to finish preparation.
            log = (path / "pytest.log").read_text()
            if "ERROR at teardown" in log or "could not remove temporary" in log:
                raise RuntimeError(f"Check cleanup in {path}")
            if (path / REPORT).exists():
                rows = read(path / REPORT)["rounds"]
                outside = any(r.get("external_hits") for r in rows)
                if not outside and "opponent" not in log and "referee" not in log:
                    raise RuntimeError(f"Check gameplay failure in {path}")
            path.rename(root / f"invalid-{path.name}-{time.time_ns()}")
        path.mkdir(parents=True)
        (path / "digest").write_text(digest(program) + "\n")
        env = dict(
            os.environ,
            WOWSWARM_ROTATION_ENEMY=str(enemy),
            WOWSWARM_ROTATION_FIELD=site,
            WOWSWARM_ROTATION_RESULTS=str(path),
            WOWSWARM_ROTATION_SCRIPTS=str(program),
        )
        args = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "0",
            "--long-scenarios",
            "tests/server/test_rotation_profiles.py::test_rotation_profile[Frost]",
        ]
        with (path / "pytest.log").open("w") as log:
            proc = subprocess.run(args, env=env, stdout=log, stderr=subprocess.STDOUT)
        if proc.returncode == 0:
            report = validate(path, program, enemy)
            print(time.ctime(), root.name, site, arm, score(report), flush=True)
            return
        print(time.ctime(), path.name, "fixture failed", attempt + 1, flush=True)
    raise RuntimeError(f"Check fixture at {path}")


def paired(root, parent, propose, number):
    # Run the controls at half the sites during inference. Each site runs
    # serially to prevent interaction between mages and summoned opponents.
    root.mkdir(exist_ok=True, parents=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        first = {
            site: pool.submit(live, root, site, "parent", parent)
            for i, site in enumerate(SITES)
            if i % 2 != number % 2
        }
        revision = propose()

        def finish(site):
            if site in first:
                first[site].result()
            live(root, site, "revision", revision)
            if site not in first:
                live(root, site, "parent", parent)

        list(pool.map(finish, SITES))
    a, count_a = verify(root, "parent", parent)
    b, count_b = verify(root, "revision", revision)
    for x, y in zip(a, b, strict=True):
        if x["site"] != y["site"] or x["rounds"][0]["start"] != y["rounds"][0]["start"]:
            raise ValueError(f"Unmatched starting states at {x['site']}")
    before, after = list(map(score, a)), list(map(score, b))
    write(
        root / "scores.json",
        dict(parent=before, revision=after, verified_commands=count_a + count_b),
    )
    return revision, before, after


def experiment(base, output):
    parent, history, memory = initial(base)
    original = parent
    for number in range(1, 11):
        root = output / f"g{number:02}"
        print(time.ctime(), "start", root.name, digest(parent)[:12], flush=True)

        def propose(root=root, parent=parent, history=history, number=number):
            for i in range(3):
                dest = root if i == 0 else root / f"attempt-{i + 1}"
                candidate = review(
                    dest, parent, history, memory, 27000 + number + 100 * i, output / "Frost.json"
                )
                if candidate is not None:
                    return candidate
            raise RuntimeError(f"No submission after three reviews in {root}")

        revision, before, after = paired(root, parent, propose, number)
        accepted = promote(before, after)
        result = entry(number, parent, revision, before, after, accepted)
        memory.append(result)
        write(root / "result.json", result)
        print(
            time.ctime(), "scored", number, result["before"], result["after"], accepted, flush=True
        )
        if accepted:
            parent = revision
        history = paths(root, "revision" if accepted else "parent")
    write(output / "selected.json", dict(program=digest(parent), trials=memory))
    root = output / "validation"
    _, before, after = paired(root, original, lambda: parent, 11)
    write(output / "validation.json", dict(original=summarize(before), selected=summarize(after)))
    print(time.ctime(), "validation", read(output / "validation.json"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base", type=Path, help="Directory with second, third, and deltas experiments"
    )
    parser.add_argument("output", type=Path, help="Dedicated run directory containing Frost.json")
    args = parser.parse_args()
    required = dict(
        WOWSWARM_HOST="127.0.0.2",
        WOWSWARM_WORLD_HOST="127.0.0.2",
        WOWSWARM_PHASE2_AUDIT="1",
        WOWSWARM_REQUIRE_SERVER="1",
        WOWSWARM_ROTATION_EQUIPPED="1",
        WOWSWARM_ROTATION_SERIES="cycle",
        WOWSWARM_ROTATION_COMBAT_SECONDS="120",
        WOWSWARM_ROTATION_PULLS="6",
        WOWSWARM_ROTATION_ALLOW_STUNS="1",
    )
    if any(os.getenv(k) != v for k, v in required.items()):
        parser.error("Requires the isolated, audited six-pull rotation fixture")
    experiment(args.base.resolve(), args.output.resolve())
