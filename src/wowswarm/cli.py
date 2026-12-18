"""Command line for server administration, inference checks and player agents."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sqlite3
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zipfile import BadZipFile

from wowswarm.agent import (
    AgentLimits,
    AgentMemory,
    AgentRunner,
    InferenceError,
    InferenceSettings,
    OpenAICompatibleBackend,
    Swarm,
    SwarmConfig,
)
from wowswarm.agent.archive import archive_agent, list_archives, read_timeline
from wowswarm.agent.inference_stream import InferenceStreamBackend
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.config import ServerSettings, load_env
from wowswarm.evaluation import (
    EvaluationConfig,
    EvaluationError,
    evaluate_starting_quest,
    write_report,
)
from wowswarm.gm import GMCommandError, GMError, SoapGM
from wowswarm.server.console import send_console_line
from wowswarm.viewer import ViewerConfigError, run_viewer


def _gm(settings: ServerSettings) -> SoapGM:
    if not settings.admin_account or not settings.admin_password:
        sys.exit("Set WOWSWARM_ADMIN_ACCOUNT and WOWSWARM_ADMIN_PASSWORD in .env first.")
    return SoapGM(
        settings.host, settings.soap_port, settings.admin_account, settings.admin_password
    )


def cmd_gm(args: argparse.Namespace) -> int:
    gm = _gm(ServerSettings.from_env())
    try:
        print(gm.execute(" ".join(args.command)).rstrip())
    except GMCommandError as exc:
        print(exc.output.rstrip() or str(exc), file=sys.stderr)
        return 1
    except GMError as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    """Create the SOAP admin account through the server console, if SOAP does not work yet."""
    settings = ServerSettings.from_env()
    gm = _gm(settings)
    try:
        gm.execute("server info")
        print(f"SOAP already works as {settings.admin_account}; nothing to do.")
        return 0
    except GMError:
        pass

    if len(settings.admin_password) > 16:
        sys.exit("WOWSWARM_ADMIN_PASSWORD must be at most 16 characters (a 1.12 client limit).")
    for word in (settings.admin_account, settings.admin_password):
        if not word or any(ch.isspace() for ch in word):
            sys.exit("Account name and password must be non-empty and contain no spaces.")

    # The console echoes every command into the container log, so it only ever sees a
    # throwaway password. The real one is set over SOAP, which does not log commands.
    account = settings.admin_account
    temporary = secrets.token_hex(8)
    print(f"Creating {account} through the server console ...")
    send_console_line(args.container, f"account create {account} {temporary}")
    send_console_line(args.container, f"account set gmlevel {account} 6")

    temp_gm = SoapGM(settings.host, settings.soap_port, account, temporary)
    if not _wait_for_soap(temp_gm):
        return 1
    temp_gm.execute(
        f"account set password {account} {settings.admin_password} {settings.admin_password}"
    )
    if not _wait_for_soap(gm):
        return 1
    print(gm.execute("server info").rstrip())
    print(f"SOAP works as {account}.")
    return 0


async def _check_inference(settings: InferenceSettings) -> int:
    backend = OpenAICompatibleBackend(settings)
    try:
        reply = await backend.complete(
            [
                {
                    "role": "user",
                    "content": "Reply with the single word ready. This is a connectivity check.",
                }
            ]
        )
    except InferenceError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(f"model: {reply.model or settings.model}")
    print(reply.content.strip()[:500])
    return 0


def cmd_inference(args: argparse.Namespace) -> int:
    settings = InferenceSettings.from_env()
    if args.url:
        settings = replace(settings, base_url=args.url.rstrip("/"))
    if args.model:
        settings = replace(settings, model=args.model)
    return asyncio.run(_check_inference(settings))


def cmd_viewer_run(args: argparse.Namespace) -> int:
    try:
        asyncio.run(run_viewer(load_env()))
    except ViewerConfigError as exc:
        print(f"viewer configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0


def _agent_data_dir(args: argparse.Namespace, env: dict[str, str]) -> Path:
    return Path(
        args.data_dir or env.get("WOWSWARM_AGENT_DATA_DIR", "~/.local/share/wowswarm/agents")
    ).expanduser()


def _agent_archive_dir(args: argparse.Namespace, env: dict[str, str]) -> Path:
    if args.archive_dir:
        return Path(args.archive_dir).expanduser()
    return _agent_data_dir(args, env) / "archives"


async def _run_agent(
    args: argparse.Namespace, env: dict[str, str], inference: InferenceSettings
) -> int:
    account = args.account or env.get("WOWSWARM_AGENT_ACCOUNT", "")
    character = args.character or env.get("WOWSWARM_AGENT_CHARACTER", "")
    password = env.get(args.password_env, "")
    goal = args.goal or env.get("WOWSWARM_AGENT_GOAL", "Complete a quest in your starting zone.")
    if not account or not password or not character:
        print(
            "Set the agent account, password environment variable and character "
            "(see docs/agent.md).",
            file=sys.stderr,
        )
        return 2
    for value in (account, character):
        if Path(value).name != value:
            print("Agent account and character must be single path components", file=sys.stderr)
            return 2

    data_dir = _agent_data_dir(args, env)
    agent_id = f"{account}-{character}"
    agent_dir = data_dir / agent_id
    agent_dir.mkdir(parents=True, exist_ok=True)
    server = ServerSettings.from_env(env)
    client = HeadlessClient(
        server,
        account,
        password,
        journal_path=agent_dir / "journal.jsonl",
    )
    memory = AgentMemory(data_dir, agent_id=agent_id)
    try:
        await client.connect()
        await client.enter_world(
            character,
            race=args.race,
            class_=args.class_,
            gender=args.gender,
        )
        runner = AgentRunner(
            client,
            InferenceStreamBackend(OpenAICompatibleBackend(inference), client),
            memory,
            goal=goal,
            limits=AgentLimits.from_env(env),
        )
        result = await runner.run(max_model_calls=args.max_model_calls)
        print(
            json.dumps(
                {
                    "reason": result.reason,
                    "model_calls": result.model_calls,
                    "policy_runs": result.policy_runs,
                    "reflections": result.reflections,
                    "strategy": result.strategy,
                    "last_report": result.last_report,
                },
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return 0 if result.reason in ("model_finished", "max_model_calls") else 1
    finally:
        await client.close()
        memory.close()


def cmd_agent_run(args: argparse.Namespace) -> int:
    if args.max_model_calls is not None and args.max_model_calls < 1:
        print("--max-model-calls must be positive", file=sys.stderr)
        return 2
    env = load_env()
    inference = InferenceSettings.from_env(env)
    if args.url:
        inference = replace(inference, base_url=args.url.rstrip("/"))
    if args.model:
        inference = replace(inference, model=args.model)
    try:
        return asyncio.run(_run_agent(args, env, inference))
    except KeyboardInterrupt:
        print("Agent stopped; its memory and journal are saved.", file=sys.stderr)
        return 130


def cmd_agent_archive(args: argparse.Namespace) -> int:
    env = load_env()
    account = args.account or env.get("WOWSWARM_AGENT_ACCOUNT", "")
    character = args.character or env.get("WOWSWARM_AGENT_CHARACTER", "")
    if any(not value or Path(value).name != value for value in (account, character)):
        print("Supply an account and character as single path components.", file=sys.stderr)
        return 2

    data_dir = _agent_data_dir(args, env)
    try:
        destination = archive_agent(
            data_dir / f"{account}-{character}",
            _agent_archive_dir(args, env),
            retire=args.retire,
            compress=not args.uncompressed,
        )
    except (OSError, ValueError) as exc:
        print(f"Agent archive failed: {exc}", file=sys.stderr)
        return 2
    print(destination)
    return 0


def cmd_agent_archives(args: argparse.Namespace) -> int:
    root = _agent_archive_dir(args, load_env())
    try:
        archives = list_archives(root)
    except OSError as exc:
        print(f"Archive listing failed: {exc}", file=sys.stderr)
        return 2
    if not archives:
        print(f"No archives found in {root.resolve()}.")
    for path, size in archives:
        print(f"{size:>12,} bytes  {path}")
    return 0


def cmd_agent_timeline(args: argparse.Namespace) -> int:
    source = Path(args.archive).expanduser()
    try:
        timeline = read_timeline(source)
        for entry in timeline:
            if args.jsonl:
                print(json.dumps(entry, ensure_ascii=False))
            else:
                timestamp = datetime.fromtimestamp(entry["t"], UTC)
                details = json.dumps(entry["data"], ensure_ascii=False)
                print(f"{timestamp.isoformat(timespec='milliseconds')}  {entry['kind']}  {details}")
    except (
        OSError,
        ValueError,
        sqlite3.Error,
        KeyError,
        TypeError,
        OverflowError,
        BadZipFile,
    ) as exc:
        print(f"Archive timeline failed for {source}: {exc}", file=sys.stderr)
        return 2
    return 0


async def _run_swarm(
    args: argparse.Namespace, env: dict[str, str], inference: InferenceSettings
) -> int:
    try:
        config = SwarmConfig.from_json(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Invalid swarm config: {exc}", file=sys.stderr)
        return 2
    data_dir = _agent_data_dir(args, env)
    swarm = Swarm(
        config.agents,
        server=ServerSettings.from_env(env),
        inference=inference,
        data_dir=data_dir,
        env=env,
        limits=AgentLimits.from_env(env),
    )
    results = await swarm.run(max_model_calls=args.max_model_calls)
    print(
        json.dumps(
            {
                agent_id: {
                    "reason": result.reason,
                    "model_calls": result.model_calls,
                    "policy_runs": result.policy_runs,
                    "reflections": result.reflections,
                    "strategy": result.strategy,
                    "last_report": result.last_report,
                }
                for agent_id, result in results.items()
            },
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )
    return (
        0
        if all(
            result.reason in ("model_finished", "max_model_calls") for result in results.values()
        )
        else 1
    )


def cmd_swarm_run(args: argparse.Namespace) -> int:
    if args.max_model_calls is not None and args.max_model_calls < 1:
        print("--max-model-calls must be positive", file=sys.stderr)
        return 2
    env = load_env()
    inference = InferenceSettings.from_env(env)
    if args.url:
        inference = replace(inference, base_url=args.url.rstrip("/"))
    if args.model:
        inference = replace(inference, model=args.model)
    try:
        return asyncio.run(_run_swarm(args, env, inference))
    except KeyboardInterrupt:
        print("Swarm stopped; agent memories and journals are saved.", file=sys.stderr)
        return 130


async def _run_evaluation(
    args: argparse.Namespace,
    env: dict[str, str],
    inference: InferenceSettings,
) -> int:
    report = await evaluate_starting_quest(
        ServerSettings.from_env(env),
        inference,
        EvaluationConfig(
            trials=args.trials,
            max_model_calls=args.max_model_calls,
            data_dir=Path(args.data_dir).expanduser() if args.data_dir else None,
        ),
    )
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    print(rendered)
    if args.output:
        write_report(report, args.output)
    return 0 if report["summary"]["success_rate"] >= args.min_success_rate else 1


def cmd_eval(args: argparse.Namespace) -> int:
    if args.trials < 1:
        print("--trials must be positive", file=sys.stderr)
        return 2
    if args.max_model_calls < 1:
        print("--max-model-calls must be positive", file=sys.stderr)
        return 2
    if not 0 <= args.min_success_rate <= 1:
        print("--min-success-rate must be between 0 and 1", file=sys.stderr)
        return 2
    env = load_env()
    inference = InferenceSettings.from_env(env)
    if args.url:
        inference = replace(inference, base_url=args.url.rstrip("/"))
    if args.model:
        inference = replace(inference, model=args.model)
    try:
        return asyncio.run(_run_evaluation(args, env, inference))
    except (EvaluationError, ClientError, GMError) as exc:
        print(f"Evaluation failed: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Evaluation interrupted; disposable accounts were cleaned up.", file=sys.stderr)
        return 130


def _wait_for_soap(gm: SoapGM, timeout: float = 30) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            gm.execute("server info")
            return True
        except GMError as exc:
            if time.monotonic() > deadline:
                print(f"SOAP still fails: {exc}", file=sys.stderr)
                print("Check the console output: scripts/server logs mangosd", file=sys.stderr)
                return False
            time.sleep(2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wowswarm")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gm = sub.add_parser("gm", help="run a GM command over SOAP and print its output")
    p_gm.add_argument("command", nargs="+")
    p_gm.set_defaults(func=cmd_gm)

    p_boot = sub.add_parser("bootstrap", help="create the SOAP admin account (once)")
    p_boot.add_argument("--container", required=True, help="mangosd container id")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_inference = sub.add_parser(
        "inference", help="check an OpenAI-compatible local inference server"
    )
    p_inference.add_argument("--url", help="override WOWSWARM_INFERENCE_URL")
    p_inference.add_argument("--model", help="override WOWSWARM_MODEL")
    p_inference.set_defaults(func=cmd_inference)

    p_viewer = sub.add_parser("viewer", help="run the graphical WoW viewer bridge")
    viewer_sub = p_viewer.add_subparsers(dest="viewer_command", required=True)
    p_viewer_run = viewer_sub.add_parser("run", help="listen for view requests and control it")
    p_viewer_run.set_defaults(func=cmd_viewer_run)

    p_agent = sub.add_parser("agent", help="manage a persistent player agent")
    agent_sub = p_agent.add_subparsers(dest="agent_command", required=True)
    p_agent_run = agent_sub.add_parser("run", help="connect and run one player agent")
    p_agent_run.add_argument("--account", help="account name (default WOWSWARM_AGENT_ACCOUNT)")
    p_agent_run.add_argument(
        "--password-env",
        default="WOWSWARM_AGENT_PASSWORD",
        help="environment variable holding the password (never pass it as an argument)",
    )
    p_agent_run.add_argument(
        "--character", help="character name (default WOWSWARM_AGENT_CHARACTER)"
    )
    p_agent_run.add_argument("--goal", help="persistent goal; default from the environment")
    p_agent_run.add_argument("--race", default="human")
    p_agent_run.add_argument("--class", dest="class_", default="warrior")
    p_agent_run.add_argument("--gender", default="male")
    p_agent_run.add_argument("--data-dir", help="private state directory for this agent")
    p_agent_run.add_argument("--url", help="override WOWSWARM_INFERENCE_URL")
    p_agent_run.add_argument("--model", help="override WOWSWARM_MODEL")
    p_agent_run.add_argument("--max-model-calls", type=int, help="stop after this many calls")
    p_agent_run.set_defaults(func=cmd_agent_run)

    p_archive = agent_sub.add_parser(
        "archive", help="archive memory and journal after stopping an agent"
    )
    p_archive.add_argument("--account", help="account name (default WOWSWARM_AGENT_ACCOUNT)")
    p_archive.add_argument("--character", help="character name (default WOWSWARM_AGENT_CHARACTER)")
    p_archive.add_argument("--data-dir", help="agent state root (default WOWSWARM_AGENT_DATA_DIR)")
    p_archive.add_argument("--archive-dir", help="archive root (default <data-dir>/archives)")
    p_archive.add_argument(
        "--retire",
        action="store_true",
        help="remove live state after archiving so name reuse starts fresh",
    )
    p_archive.add_argument(
        "--uncompressed", action="store_true", help="save a directory instead of a compressed ZIP"
    )
    p_archive.set_defaults(func=cmd_agent_archive)

    p_archives = agent_sub.add_parser("archives", help="list saved agent archives and sizes")
    p_archives.add_argument("--data-dir", help="agent state root (default WOWSWARM_AGENT_DATA_DIR)")
    p_archives.add_argument("--archive-dir", help="archive root (default <data-dir>/archives)")
    p_archives.set_defaults(func=cmd_agent_archives)

    p_timeline = agent_sub.add_parser("timeline", help="show an archive's recorded agent timeline")
    p_timeline.add_argument("archive", help="path to an archive from agent archives")
    p_timeline.add_argument("--jsonl", action="store_true", help="emit one JSON object per line")
    p_timeline.set_defaults(func=cmd_agent_timeline)

    p_swarm = sub.add_parser("swarm", help="run several persistent player agents together")
    swarm_sub = p_swarm.add_subparsers(dest="swarm_command", required=True)
    p_swarm_run = swarm_sub.add_parser("run", help="connect and run a configured swarm")
    p_swarm_run.add_argument("--config", required=True, help="JSON roster of agents")
    p_swarm_run.add_argument("--data-dir", help="private state directory for all agents")
    p_swarm_run.add_argument("--url", help="override WOWSWARM_INFERENCE_URL")
    p_swarm_run.add_argument("--model", help="override WOWSWARM_MODEL")
    p_swarm_run.add_argument("--max-model-calls", type=int, help="stop each agent after this many")
    p_swarm_run.set_defaults(func=cmd_swarm_run)

    p_eval = sub.add_parser("eval", help="run bounded, server-verified real-model evaluations")
    p_eval.add_argument("scenario", choices=["starting-quest"])
    p_eval.add_argument("--trials", type=int, default=1)
    p_eval.add_argument("--max-model-calls", type=int, default=30)
    p_eval.add_argument("--data-dir", help="keep journals and memory under this directory")
    p_eval.add_argument("--output", help="also write the JSON report to this file")
    p_eval.add_argument("--min-success-rate", type=float, default=0.0)
    p_eval.add_argument("--url", help="override WOWSWARM_INFERENCE_URL")
    p_eval.add_argument("--model", help="override WOWSWARM_MODEL")
    p_eval.set_defaults(func=cmd_eval)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
