"""Command line for server administration, inference checks and the viewer."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sqlite3
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

from wowswarm.config import ServerSettings, load_env
from wowswarm.gm import GMCommandError, GMError, SoapGM
from wowswarm.inference import InferenceError, InferenceSettings, OpenAICompatibleBackend
from wowswarm.runtime import SandboxError, SkillDebugger, SkillLibrary
from wowswarm.runtime.authoring import AUTHOR_SCHEMA, author_skill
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


def cmd_replay_skill(args: argparse.Namespace) -> int:
    if not args.library.is_file():
        print(f"Skill library does not exist at {args.library}", file=sys.stderr)
        return 2
    try:
        report = SkillDebugger(SkillLibrary(args.library, {})).replay(args.attempt_id)
    except (KeyError, SandboxError, ValueError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2
    print(json.dumps(asdict(report), indent=2))
    return 0 if report.matched else 1


def cmd_author_skill(args: argparse.Namespace) -> int:
    if not args.library.is_file():
        print(f"Skill library does not exist at {args.library}", file=sys.stderr)
        return 2
    try:
        library = SkillLibrary(args.library, {})
        settings = InferenceSettings.from_env()
        if args.model is not None:
            settings = replace(settings, model=args.model)
        backend = OpenAICompatibleBackend(settings, response_schema=AUTHOR_SCHEMA)
        definition = asyncio.run(
            author_skill(
                backend,
                goal=args.goal,
                evidence=json.loads(args.evidence.read_text()),
                skills=[
                    card.to_dict()
                    for card in library.find_skills(
                        args.goal,
                        limit=12,
                        include_unmatched=True,
                    )
                ],
            )
        )
    except (OSError, ValueError, InferenceError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2
    print(json.dumps(definition, indent=2))
    return 0


def cmd_publish_skill(args: argparse.Namespace) -> int:
    if not args.library.is_file():
        print(f"Skill library does not exist at {args.library}", file=sys.stderr)
        return 2
    try:
        library = SkillLibrary(args.library, {})
        ref = library.publish_authored(json.loads(args.definition.read_text()))
    except (KeyError, OSError, ValueError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2
    print(f"{ref.name}@{ref.revision}")
    return 0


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

    p_replay = sub.add_parser("replay-skill", help="replay a recorded skill failure offline")
    p_replay.add_argument("library", type=Path, help="path to the SQLite skill library")
    p_replay.add_argument("attempt_id", help="attempt ID from the skill outcome history")
    p_replay.set_defaults(func=cmd_replay_skill)

    p_author = sub.add_parser("author-skill", help="have a model draft a data-only skill")
    p_author.add_argument("library", type=Path, help="path to the agent's SQLite skill library")
    p_author.add_argument("evidence", type=Path, help="JSON containing the observed episode")
    p_author.add_argument("--goal", required=True, help="capability the skill should provide")
    p_author.add_argument("--model", help="override WOWSWARM_MODEL for the skill author")
    p_author.set_defaults(func=cmd_author_skill)

    p_publish = sub.add_parser(
        "publish-skill",
        help="validate and store an authored skill revision",
    )
    p_publish.add_argument("library", type=Path, help="path to the agent's SQLite skill library")
    p_publish.add_argument("definition", type=Path, help="JSON authored skill definition")
    p_publish.set_defaults(func=cmd_publish_skill)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
