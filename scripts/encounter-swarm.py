#!/usr/bin/env python3
"""Provision or resume private persistent characters with encounter control."""

import argparse
import asyncio
import contextlib
import fcntl
import json
import logging
import os
import signal
import time
import urllib.request
from dataclasses import replace
from pathlib import Path

from wowswarm.client.auth import AuthError
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.evaluation import (
    EvaluationDatabase,
    admin_gm,
    create_account,
    new_character_name,
    wait_for_account,
)
from wowswarm.evaluation.adventuring import ADVENTURING_GOAL
from wowswarm.evaluation.local_fleet import low_space_volume
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.inference.admission import InferenceAdmission, ProcessSocialAdmission
from wowswarm.inference.ollama import TimedOllamaBackend
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry
from wowswarm.runtime.authoring import WORKSPACE_SCHEMA
from wowswarm.runtime.learning import REFLECTION_SCHEMA
from wowswarm.runtime.outcome_replay import load_foundation

ROOT: Path
SETTINGS = replace(ServerSettings.from_env(), avoid_deep_water=True)
TOKENIZER: QwenChatTokens
OLLAMA = os.environ.get("WOWSWARM_PLANNER_HOST", "http://127.0.0.1:11439")
MODEL = "qwen3.5:9b-q4_K_M"
LEARNER = InferenceSettings(
    base_url=os.environ.get("WOWSWARM_LEARNER_URL", "http://127.0.0.1:11440/v1"),
    model="qwen3:14b",
    temperature=0,
    timeout=60,
    reasoning_effort="none",
)
PLANNER_SLOTS = 3
INFERENCE = InferenceSettings(
    base_url=f"{OLLAMA}/v1", model=MODEL, temperature=0.2, timeout=180, reasoning_effort="none"
)
CHARACTERS = [
    ("human", "warrior"),
    ("dwarf", "hunter"),
    ("night_elf", "druid"),
    ("orc", "shaman"),
    ("undead", "mage"),
]


LOCAL_ROSTER = [
    ("human", "paladin"),
    ("human", "mage"),
    ("human", "rogue"),
    ("human", "priest"),
    ("dwarf", "warrior"),
    ("dwarf", "paladin"),
    ("gnome", "mage"),
    ("night_elf", "druid"),
    ("night_elf", "rogue"),
    ("night_elf", "priest"),
    ("orc", "warrior"),
    ("orc", "shaman"),
    ("troll", "mage"),
    ("troll", "priest"),
    ("tauren", "druid"),
    ("tauren", "shaman"),
    ("tauren", "warrior"),
    ("undead", "rogue"),
    ("undead", "priest"),
    ("undead", "mage"),
]


def save(name, payload):
    target = ROOT / name
    pending = target.with_suffix(".tmp")
    fd = os.open(pending, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(payload, indent=2, default=str) + "\n")
    pending.replace(target)


async def open_character(entry, *, create=False):
    client = HeadlessClient(
        SETTINGS,
        entry["account"],
        entry["password"],
        journal_path=ROOT / entry["name"] / "client.jsonl",
        travel_knowledge_path=ROOT / entry["name"] / "travel.json",
    )
    try:
        await client.connect()
        if create:
            await client.create_character(entry["name"], race=entry["race"], class_=entry["class"])
        await client.enter_world(entry["name"], race=entry["race"], class_=entry["class"])
        return client
    except BaseException:
        await client.close()
        raise


def agent_session(player, state, goal, telemetry, admission):
    def complete():
        character = player.snapshot().get("character")
        return "Reached level 20" if character and character["level"] >= 20 else None

    if isinstance(admission, ProcessSocialAdmission):
        return QuestBaseline(
            player,
            None,
            None,
            state,
            goal,
            local_planner=LocalQuestPlanner(sustained=True),
            death_budget=10_000,
            completion_check=complete,
            telemetry=telemetry,
            survival=True,
            predictive_mode=PREDICTIVE_MODE,
            foundation=FOUNDATION,
            memory_journal=state / "client.jsonl",
            local_exploration=True,
            hierarchical_search=HIERARCHICAL_SEARCH,
            inference_admission=admission,
        )
    baseline = QuestBaseline(
        player,
        OpenAICompatibleBackend(INFERENCE, response_schema=lambda: baseline.response_schema),
        TOKENIZER,
        state,
        goal,
        death_budget=10_000,
        completion_check=complete,
        telemetry=telemetry,
        survival=True,
        predictive_mode=PREDICTIVE_MODE,
        foundation=FOUNDATION,
        memory_journal=state / "client.jsonl",
        dreaming=False,
        local_exploration=True,
        hierarchical_search=HIERARCHICAL_SEARCH,
        learning_backends=(
            TimedOllamaBackend(
                replace(LEARNER, max_tokens=800),
                response_schema=REFLECTION_SCHEMA,
                record=lambda _kind, **data: baseline._audit("reflection_inference", **data),
            ),
            TimedOllamaBackend(
                replace(LEARNER, max_tokens=2400),
                response_schema=WORKSPACE_SCHEMA,
                record=lambda _kind, **data: baseline._audit("authoring_inference", **data),
            ),
        ),
        planner_reply_timeout=185,
        inference_admission=admission,
    )
    return baseline


async def wait_for_stop(stop):
    while not stop.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=30)
        if not stop.is_set() and (volume := low_space_volume(ROOT)):
            logging.error("Logging out to preserve disk space on %s", volume)
            stop.set()


async def play(entry, stop, ready, admission):
    client = None
    name = entry["name"]
    state = ROOT / name
    if (state / "transitions.sqlite.zst").exists() and not (state / "transitions.sqlite").exists():
        raise SystemExit(f"Restore archived transitions for {name} before resuming")
    while not stop.is_set():
        if volume := low_space_volume(ROOT):
            logging.error("Insufficient disk space on %s", volume)
            stop.set()
            return
        baseline = task = disconnected = stopped = None
        try:
            if client is None:
                client = await open_character(entry)
            if str(client.guid) != entry["guid"]:
                raise RuntimeError(f"Character identity changed for {name}")
            player = PlayerAPI(client)

            async with AgentTelemetry.session(client, SETTINGS.dashboard_url) as telemetry:
                baseline = agent_session(player, state, ADVENTURING_GOAL, telemetry, admission)
                # Persistent CPU agents run until goal, stop or disconnect.
                limit = None if baseline.local_planner is not None else 5000
                task = asyncio.create_task(baseline.run(max_decisions=limit))

                disconnected = asyncio.create_task(client.closed.wait())
                stopped = asyncio.create_task(wait_for_stop(stop))
                ready.set()
                done, _ = await asyncio.wait(
                    {task, disconnected, stopped},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in done:
                    task.result()
                    if baseline.completion_check():
                        return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.exception("%s will reconnect after %s", name, type(exc).__name__)
        finally:
            tasks = [item for item in (task, disconnected, stopped) if item is not None]
            for item in tasks:
                if not item.done():
                    item.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if baseline is not None and client is not None:
                with contextlib.suppress(Exception):
                    summary = baseline.report()
                    summary["character"] = PlayerAPI(client).snapshot()["character"]
                    pending = state / "summary.tmp"
                    pending.write_text(json.dumps(summary, indent=2, default=str) + "\n")
                    pending.replace(state / "summary.json")
            if client is not None:
                with contextlib.suppress(Exception):
                    if stop.is_set() and not client.closed.is_set():
                        async with asyncio.timeout(25):
                            await client.logout()
                with contextlib.suppress(Exception):
                    await client.close()
            client = None
        if not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=4)


async def provision(*, local=False):
    gm = admin_gm(SETTINGS)
    path = ROOT / "accounts.json"
    entries = json.loads(path.read_text()) if path.exists() else []
    slots = LOCAL_ROSTER if local else CHARACTERS * 2
    if [(e["race"], e["class"]) for e in entries] != slots[: len(entries)]:
        raise RuntimeError("The existing roster does not match the requested fleet")
    for index, (race, character_class) in enumerate(slots):
        if index < len(entries):
            entry = entries[index]
            if "guid" in entry:
                continue
        else:
            account, password = await asyncio.to_thread(create_account, gm)
            entry = {
                "account": account,
                "password": password,
                "arm": "learning",
                "name": new_character_name(),
                "race": race,
                "class": character_class,
            }
            entries.append(entry)
            save("accounts.json", entries)
        (ROOT / entry["name"]).mkdir(exist_ok=True)
        db = await asyncio.to_thread(EvaluationDatabase, SETTINGS)
        try:
            await wait_for_account(db, entry["account"])
            with db.characters.cursor() as cursor:
                # Resume only a character created by this account. A name taken
                # by another player must go through the normal rename retry.
                cursor.execute(
                    "SELECT c.guid FROM characters c JOIN realmd.account a ON a.id=c.account "
                    "WHERE c.name = %s AND a.username = %s",
                    (entry["name"], entry["account"]),
                )
                existing = cursor.fetchone()
        finally:
            await asyncio.to_thread(db.close)
        for attempt in range(8):
            try:
                client = await open_character(entry, create=existing is None)
                break
            except AuthError:
                if attempt == 7:
                    raise
                await asyncio.sleep(0.5 + attempt * 0.2)
            except ClientError as exc:
                if (
                    existing is not None
                    or attempt == 7
                    or not any(
                        status in str(exc)
                        for status in ("CHAR_NAME_RESERVED", "CHAR_CREATE_NAME_IN_USE")
                    )
                ):
                    raise
                entry["name"] = new_character_name()
                save("accounts.json", entries)
                (ROOT / entry["name"]).mkdir(exist_ok=True)
        try:
            spawn = PlayerAPI(client).snapshot()["character"]
            assert spawn["level"] == 1 and spawn["alive"], entry["name"]
            entry["guid"] = str(client.guid)
            save("accounts.json", entries)
            print(f"Provisioned {entry['name']} ({race} {character_class}) at level 1.", flush=True)
        finally:
            await client.close()
    save(
        "roster.json",
        [{k: e[k] for k in ("name", "guid", "race", "class", "arm")} for e in entries],
    )
    save(
        "run.json",
        {
            "provisioned": time.time(),
            "model": "local" if local else MODEL,
            "dashboard": SETTINGS.dashboard_url,
            "characters": [{k: e[k] for k in ("name", "guid", "race", "class")} for e in entries],
        },
    )


async def local_agent(name):
    """Run one independently restartable CPU planner on a provisioned character."""
    entries = json.loads((ROOT / "accounts.json").read_text())
    entry = next((e for e in entries if e["name"] == name and e.get("guid")), None)
    if entry is None:
        raise RuntimeError("Unknown or unprovisioned character")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    with (ROOT / name / "agent.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(f"Local planner for {name}, pid {os.getpid()}", flush=True)
        activity = (
            Path(SETTINGS.data_dir) / "dashboard/inference/current.json"
            if SETTINGS.data_dir and os.getenv("WOWSWARM_SOCIAL_OVERLAY") == "1"
            else None
        )
        gate = ProcessSocialAdmission(ROOT / ".social-admission", activity_path=activity)
        await play(entry, stop, asyncio.Event(), gate)


async def run():
    entries = json.loads((ROOT / "accounts.json").read_text())
    if len(entries) != 10 or any("guid" not in entry for entry in entries):
        raise RuntimeError("Complete provisioning before starting the fleet")
    if any(entry.get("arm") != "learning" for entry in entries):
        raise RuntimeError("Mark every agent as part of the learning arm")
    with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=3) as response:
        if not any(model["name"] == MODEL for model in json.load(response)["models"]):
            raise RuntimeError("The fleet model is unavailable")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    def record_admission(event, **counts):
        with contextlib.suppress(OSError), (ROOT / "inference-admission.jsonl").open("a") as log:
            log.write(json.dumps({"t": time.time(), "kind": event, **counts}) + "\n")

    admission = InferenceAdmission(
        slots=PLANNER_SLOTS + 1,
        planner_slots=PLANNER_SLOTS,
        agents=len(entries),
        planner_timeout=20,
        background_timeout=60,
        observe=record_admission,
    )
    save(
        "policy.json",
        dict(
            mode=PREDICTIVE_MODE,
            foundation_examples=len(FOUNDATION),
            hierarchical=HIERARCHICAL_SEARCH,
            started=time.time(),
        ),
    )
    launch = time.time()
    tasks = []
    ready = []
    for entry in entries:
        event = asyncio.Event()
        ready.append(event)
        tasks.append(asyncio.create_task(play(entry, stop, event, admission)))
    print(f"Connecting {len(entries)} persistent agents to the updated runtime.", flush=True)
    save("status.json", {"status": "connecting", "pid": os.getpid()})
    try:
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready)), 45)
        except TimeoutError:
            print(
                f"{sum(event.is_set() for event in ready)} agents ready; reconnect loops continue.",
                flush=True,
            )
        else:
            save("status.json", {"status": "running", "pid": os.getpid(), "ready": len(ready)})
            if not (ROOT / "window.json").exists():
                start = time.time()
                save("window.json", {"start": start, "end": start + 10800, "early_spawn": launch})
            print("All ten agents running.", flush=True)
        await stop.wait()
    finally:
        stop.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 45)
        save("status.json", {"status": "stopped", "time": time.time()})
        print("Agents stopped; their accounts and saved state are retained.", flush=True)


def main():
    global ROOT, TOKENIZER, HIERARCHICAL_SEARCH, PREDICTIVE_MODE, FOUNDATION
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("provision", "run"))
    parser.add_argument("directory", type=Path, help="Private state directory outside the checkout")
    parser.add_argument(
        "--local-twenty", action="store_true", help="Provision the balanced twenty-agent roster"
    )
    parser.add_argument(
        "--local-agent", help="Run one named local planner with shared GPU admission"
    )
    parser.add_argument("--tokenizer", type=Path, help="Local Qwen chat tokenizer")
    parser.add_argument(
        "--hierarchical-search",
        action="store_true",
        help="Use persistent area hypotheses and local terrain search without vision",
    )
    parser.add_argument("--prediction", choices=("active", "shadow", "off"), default="active")
    parser.add_argument(
        "--foundation", type=Path, help="Frozen mechanics model from disposable trials"
    )
    args = parser.parse_args()
    PREDICTIVE_MODE = None if args.prediction == "off" else args.prediction
    FOUNDATION = load_foundation(args.foundation)
    HIERARCHICAL_SEARCH = args.hierarchical_search
    ROOT = args.directory.resolve()
    if ROOT.is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("Choose a private state directory outside the repository")
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ROOT.stat().st_mode & 0o077:
        parser.error("The agent directory must be private (mode 0700)")
    os.environ["WOWSWARM_PHASE2_AUDIT"] = "1"
    if args.local_agent:
        if args.mode != "run":
            parser.error("Use --local-agent with run")
        from wowswarm.evaluation.quest_ranker import load

        load()
        asyncio.run(local_agent(args.local_agent))
        return
    with (ROOT / "runner.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.mode == "provision":
            asyncio.run(provision(local=args.local_twenty))
        else:
            TOKENIZER = QwenChatTokens(args.tokenizer or ROOT / "tokenizer.json")
            asyncio.run(run())


if __name__ == "__main__":
    main()
