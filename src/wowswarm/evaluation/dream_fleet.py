"""Run one exclusive fleet dreaming cycle using supervisor commands."""

import argparse
import asyncio
import fcntl
import json
import os
import sys
import time
from pathlib import Path

from wowswarm.runtime.dream_cycle import DreamCycle, DreamFleet, sleep_notice


async def _command(argv: list[str], *, timeout: float, env: dict | None = None) -> None:
    process = await asyncio.create_subprocess_exec(*argv, env=env)
    try:
        async with asyncio.timeout(timeout):
            code = await process.wait()
    except (asyncio.CancelledError, TimeoutError):
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if code:
        raise RuntimeError(f"{Path(argv[0]).name} exited with status {code}")


async def run_cycle(config: dict, hour_start: int) -> dict[str, str]:
    agents = {name: Path(path) for name, path in config["agents"].items()}

    async def warn(names, deadline):
        for name in names:
            sleep_notice(agents[name], deadline)

    async def sleep():
        await _command(config["sleep_command"], timeout=120)

    async def finish():
        await _command(config["unload_command"], timeout=120)

    async def wake():
        await _command(
            config["wake_command"],
            timeout=120,
            env={**os.environ, "WOWSWARM_DREAMING": "1"},
        )

    async def review(agent, start, end):
        directory = agents[agent]
        await _command(
            [
                sys.executable,
                "-m",
                "wowswarm.evaluation.dreaming",
                str(directory),
                str(directory / "dream-report.json"),
                "--start",
                str(start),
                "--ollama",
                config["ollama"],
                "--model",
                config["model"],
                *config.get("review_options", []),
            ],
            timeout=config.get("review_timeout", 1800),
        )

    fleet = DreamFleet(sleep, finish, wake, warn)
    return await DreamCycle(
        fleet,
        review,
        seconds=config.get("cycle_timeout", 3600),
    ).run(agents, hour_start)


async def run_hourly(config: dict) -> None:
    while True:
        start = int(time.time())
        await asyncio.sleep(3600 - 300)
        print(json.dumps(await run_cycle(config, start)), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configuration", type=Path)
    schedule = parser.add_mutually_exclusive_group(required=True)
    schedule.add_argument("--start", type=int, help="Start of the recorded hour")
    schedule.add_argument("--hourly", action="store_true", help="Dream after every hour of play")
    args = parser.parse_args()
    config = json.loads(args.configuration.read_text())
    with args.configuration.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.hourly:
            asyncio.run(run_hourly(config))
        else:
            print(json.dumps(asyncio.run(run_cycle(config, args.start)), indent=2))


if __name__ == "__main__":
    main()
