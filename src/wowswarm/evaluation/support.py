"""Reusable evaluation infrastructure for server-verified trials.

This module contains only generic metering, disposable-account, database,
anticheat and reporting helpers. Scenario runners and agent-specific metrics
belong in their own evaluation modules.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import statistics
import time
from pathlib import Path
from typing import Any

import pymysql

from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.gm import GMCommandError, SoapGM
from wowswarm.inference import InferenceError, InferenceUnavailable, ModelReply

_SYLLABLES = ["ka", "lo", "mi", "ra", "te", "vu", "zo", "ne", "si", "da", "fe", "go"]


class EvaluationError(Exception):
    """An evaluation could not be run or could not clean up after a trial."""


class MeteredBackend:
    """Count real model calls, latency and provider-reported usage for one trial."""

    def __init__(self, backend) -> None:
        self.backend = backend
        self.calls = 0
        self.seconds = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.tokens_reported_calls = 0

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        started = time.monotonic()
        try:
            options = {} if max_tokens is None else {"max_tokens": max_tokens}
            reply = await self.backend.complete(messages, **options)
        except InferenceUnavailable as exc:
            # Bounded evaluations record a failed trial instead of waiting in
            # an unbounded outage-retry loop.
            raise InferenceError(str(exc)) from exc
        self.calls += 1
        self.seconds += time.monotonic() - started
        usage = reply.usage
        if usage:
            self.tokens_reported_calls += 1
        self.prompt_tokens += _int_usage(usage, "prompt_tokens")
        self.completion_tokens += _int_usage(usage, "completion_tokens")
        self.total_tokens += _int_usage(usage, "total_tokens")
        return reply

    def usage_metrics(self) -> dict:
        return {
            "endpoint_calls": self.calls,
            "endpoint_seconds": round(self.seconds, 3),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "usage_reported_calls": self.tokens_reported_calls,
        }


def _int_usage(usage: dict, key: str) -> int:
    value = usage.get(key, 0)
    return value if isinstance(value, int) and value >= 0 else 0


def aggregate_trials(trials: list[dict]) -> dict:
    """Summarize objective trial outcomes without treating model claims as success."""
    count = len(trials)
    successes = sum(bool(trial.get("success")) for trial in trials)
    durations = [float(trial.get("duration_seconds", 0.0)) for trial in trials]
    calls = [int(trial.get("model_calls", 0)) for trial in trials]
    return {
        "trials": count,
        "successes": successes,
        "success_rate": successes / count if count else 0.0,
        "mean_duration_seconds": round(statistics.mean(durations), 3) if durations else 0.0,
        "median_duration_seconds": round(statistics.median(durations), 3) if durations else 0.0,
        "mean_model_calls": round(statistics.mean(calls), 3) if calls else 0.0,
        "failed_actions": sum(int(trial.get("failed_actions", 0)) for trial in trials),
        "runtime_errors": sum(int(trial.get("runtime_errors", 0)) for trial in trials),
        "client_errors": sum(int(trial.get("client_errors", 0)) for trial in trials),
        "deaths": sum(bool(trial.get("died")) for trial in trials),
        "total_tokens": sum(
            int(trial["inference"]["total_tokens"])
            if isinstance(trial.get("inference"), dict)
            else 0
            for trial in trials
        ),
    }


class EvaluationDatabase:
    """Read-only database access used to verify disposable evaluation trials."""

    def __init__(self, settings: ServerSettings) -> None:
        self.settings = settings
        self.characters = self._connect("characters")
        self.realmd = self._connect("realmd")

    def _connect(self, database: str):
        return pymysql.connect(
            host=self.settings.host,
            port=self.settings.db_port,
            user=self.settings.db_user,
            password=self.settings.db_password,
            database=database,
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
        )

    def close(self) -> None:
        self.characters.close()
        self.realmd.close()

    def account_exists(self, account: str) -> bool:
        with self.realmd.cursor() as cursor:
            cursor.execute("SELECT id FROM account WHERE username = %s", (account,))
            return cursor.fetchone() is not None


def admin_gm(settings: ServerSettings) -> SoapGM:
    if not settings.admin_account or not settings.admin_password:
        raise EvaluationError(
            "WOWSWARM_ADMIN_ACCOUNT and WOWSWARM_ADMIN_PASSWORD are required for evaluations"
        )
    return SoapGM(
        settings.host,
        settings.soap_port,
        settings.admin_account,
        settings.admin_password,
    )


def new_account_name() -> str:
    return "EV" + secrets.token_hex(6).upper()


def new_character_name() -> str:
    return "".join(secrets.choice(_SYLLABLES) for _ in range(4)).capitalize()


def create_account(gm: SoapGM) -> tuple[str, str]:
    password = secrets.token_hex(8)
    last_error: Exception | None = None
    for _ in range(5):
        account = new_account_name()
        try:
            gm.execute(f"account create {account} {password}")
            return account, password
        except GMCommandError as exc:
            last_error = exc
    raise EvaluationError(f"could not create a disposable evaluation account: {last_error}")


async def delete_account(gm: SoapGM, account: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            gm.execute(f"account delete {account}")
            return
        except GMCommandError as exc:
            if time.monotonic() >= deadline:
                raise EvaluationError(
                    f"could not remove disposable evaluation account {account}: {exc}"
                ) from exc
            await asyncio.sleep(1)


async def wait_for_account_removal(
    database: EvaluationDatabase, account: str, timeout: float = 10.0
) -> None:
    deadline = time.monotonic() + timeout
    while await asyncio.to_thread(database.account_exists, account):
        if time.monotonic() >= deadline:
            raise EvaluationError(f"disposable evaluation account {account} was not removed")
        await asyncio.sleep(0.2)


async def wait_for_account(
    database: EvaluationDatabase, account: str, timeout: float = 10.0
) -> None:
    deadline = time.monotonic() + timeout
    while not await asyncio.to_thread(database.account_exists, account):
        if time.monotonic() >= deadline:
            raise EvaluationError(f"disposable evaluation account {account} was not created")
        await asyncio.sleep(0.2)


async def enter_fresh_character(
    client: HeadlessClient,
    *,
    race: str = "human",
    class_: str = "warrior",
    gender: str = "male",
    attempts: int = 8,
) -> str:
    last_error: Exception | None = None
    for _ in range(attempts):
        name = new_character_name()
        try:
            await client.enter_world(name, race=race, class_=class_, gender=gender)
            return name
        except ClientError as exc:
            last_error = exc
            if "NAME" not in str(exc):
                raise
    raise EvaluationError(f"could not create a disposable evaluation character: {last_error}")


def anticheat_path(settings: ServerSettings) -> Path | None:
    if not settings.data_dir:
        return None
    path = Path(settings.data_dir) / "mangosd" / "logs" / "Anticheat.log"
    return path if path.is_file() else None


def anticheat_log_size(settings: ServerSettings) -> int | None:
    path = anticheat_path(settings)
    return path.stat().st_size if path else None


def anticheat_findings(
    settings: ServerSettings, account: str, start: int | None
) -> list[str] | None:
    path = anticheat_path(settings)
    if path is None or start is None:
        return None
    with path.open("rb") as file:
        file.seek(start)
        lines = file.read().decode(errors="replace").splitlines()
    findings = []
    for line in lines:
        if "Cheat " in line and f"[{account}:" in line:
            findings.append(line[line.index("Cheat ") :][:300])
    return findings


def write_report(report: dict[str, Any], path: str | Path) -> None:
    destination = Path(path).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
