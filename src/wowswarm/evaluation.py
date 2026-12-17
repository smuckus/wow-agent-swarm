"""Server-verified local-model evaluations (REQUIREMENTS.md R21-R22)."""

from __future__ import annotations

import asyncio
import json
import secrets
import statistics
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pymysql

from wowswarm.agent import (
    AgentMemory,
    AgentRunner,
    InferenceError,
    InferenceSettings,
    InferenceUnavailable,
    ModelReply,
    OpenAICompatibleBackend,
)
from wowswarm.agent.backend import ModelBackend
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.gm import GMCommandError, SoapGM

STARTING_QUEST = "starting-quest"
STARTING_QUEST_ID = 783
_SYLLABLES = ["ka", "lo", "mi", "ra", "te", "vu", "zo", "ne", "si", "da", "fe", "go"]


class EvaluationError(Exception):
    """An evaluation could not be run or could not clean up after a trial."""


@dataclass(frozen=True)
class EvaluationConfig:
    trials: int = 1
    max_model_calls: int = 30
    data_dir: Path | None = None

    def validate(self) -> None:
        if self.trials < 1:
            raise ValueError("trials must be positive")
        if self.max_model_calls < 1:
            raise ValueError("max_model_calls must be positive")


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

    async def complete(self, messages: list[dict]) -> ModelReply:
        started = time.monotonic()
        try:
            reply = await self.backend.complete(messages)
        except InferenceUnavailable as exc:
            # An evaluation measures what happens in bounded trials; waiting in
            # the agent's normal outage-retry loop would make a broken endpoint
            # look like an unbounded run instead of a failed trial.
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
    successes = sum(bool(trial["success"]) for trial in trials)
    durations = [float(trial["duration_seconds"]) for trial in trials]
    calls = [int(trial["model_calls"]) for trial in trials]
    return {
        "trials": count,
        "successes": successes,
        "success_rate": successes / count if count else 0.0,
        "mean_duration_seconds": round(statistics.mean(durations), 3) if durations else 0.0,
        "median_duration_seconds": round(statistics.median(durations), 3) if durations else 0.0,
        "mean_model_calls": round(statistics.mean(calls), 3) if calls else 0.0,
        "failed_policy_actions": sum(int(trial["failed_policy_actions"]) for trial in trials),
        "policy_errors": sum(int(trial["policy_errors"]) for trial in trials),
        "client_errors": sum(int(trial["client_errors"]) for trial in trials),
        "deaths": sum(bool(trial["died"]) for trial in trials),
        "total_tokens": sum(
            int(trial["inference"]["total_tokens"])
            if isinstance(trial.get("inference"), dict)
            else 0
            for trial in trials
        ),
    }


class _EvaluationDatabase:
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

    def quest_status(self, character: str) -> dict | None:
        with self.characters.cursor() as cursor:
            cursor.execute(
                "SELECT qs.rewarded, c.xp FROM character_queststatus qs "
                "JOIN characters c ON c.guid = qs.guid "
                "WHERE c.name = %s AND qs.quest = %s",
                (character, STARTING_QUEST_ID),
            )
            return cursor.fetchone()


def _admin_gm(settings: ServerSettings) -> SoapGM:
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


def _new_account_name() -> str:
    return "EV" + secrets.token_hex(6).upper()


def _new_character_name() -> str:
    return "".join(secrets.choice(_SYLLABLES) for _ in range(4)).capitalize()


def _create_account(gm: SoapGM) -> tuple[str, str]:
    password = secrets.token_hex(8)
    last_error: Exception | None = None
    for _ in range(5):
        account = _new_account_name()
        try:
            gm.execute(f"account create {account} {password}")
            return account, password
        except GMCommandError as exc:
            last_error = exc
    raise EvaluationError(f"could not create a disposable evaluation account: {last_error}")


async def _delete_account(gm: SoapGM, account: str, timeout: float = 15.0) -> None:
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


async def _wait_for_account_removal(
    database: _EvaluationDatabase, account: str, timeout: float = 10.0
) -> None:
    deadline = time.monotonic() + timeout
    while await asyncio.to_thread(database.account_exists, account):
        if time.monotonic() >= deadline:
            raise EvaluationError(f"disposable evaluation account {account} was not removed")
        await asyncio.sleep(0.2)


async def _wait_for_account(
    database: _EvaluationDatabase, account: str, timeout: float = 10.0
) -> None:
    deadline = time.monotonic() + timeout
    while not await asyncio.to_thread(database.account_exists, account):
        if time.monotonic() >= deadline:
            raise EvaluationError(f"disposable evaluation account {account} was not created")
        await asyncio.sleep(0.2)


async def _enter_fresh_character(client: HeadlessClient) -> str:
    last_error: Exception | None = None
    for _ in range(8):
        name = _new_character_name()
        try:
            await client.enter_world(name, race="human", class_="warrior")
            return name
        except ClientError as exc:
            last_error = exc
            if "NAME" not in str(exc):
                raise
    raise EvaluationError(f"could not create a disposable evaluation character: {last_error}")


def _anticheat_path(settings: ServerSettings) -> Path | None:
    if not settings.data_dir:
        return None
    path = Path(settings.data_dir) / "mangosd" / "logs" / "Anticheat.log"
    return path if path.is_file() else None


def _anticheat_log_size(settings: ServerSettings) -> int | None:
    path = _anticheat_path(settings)
    return path.stat().st_size if path else None


def _anticheat_findings(
    settings: ServerSettings, account: str, start: int | None
) -> list[str] | None:
    path = _anticheat_path(settings)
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


async def _verify_quest(
    gm: SoapGM, database: _EvaluationDatabase, character: str, timeout: float = 10.0
) -> tuple[bool, dict | None]:
    deadline = time.monotonic() + timeout
    status = None
    while True:
        await asyncio.to_thread(gm.execute, "saveall")
        status = await asyncio.to_thread(database.quest_status, character)
        if status and status["rewarded"] == 1 and status["xp"] > 0:
            return True, status
        if time.monotonic() >= deadline:
            return False, status
        await asyncio.sleep(0.5)


async def _run_trial(
    *,
    settings: ServerSettings,
    gm: SoapGM,
    database: _EvaluationDatabase,
    raw_backend: ModelBackend,
    artifacts: Path,
    trial_number: int,
    max_model_calls: int,
) -> dict:
    account = None
    client = None
    memory = None
    log_start = _anticheat_log_size(settings)
    trial_dir = artifacts / f"trial-{trial_number:03d}"
    trial_dir.mkdir(parents=True, exist_ok=True)
    try:
        account, password = _create_account(gm)
        await _wait_for_account(database, account)
        client = HeadlessClient(
            settings,
            account,
            password,
            journal_path=trial_dir / "journal.jsonl",
        )
        await client.connect()
        character = await _enter_fresh_character(client)
        memory = AgentMemory(trial_dir, agent_id=character)
        backend = MeteredBackend(raw_backend)
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest in your starting zone.",
        )

        started = time.monotonic()
        result = await runner.run(
            max_model_calls=max_model_calls,
            stop_when=lambda: any(
                event.get("quest_id") == STARTING_QUEST_ID
                for event in client.journal.query(["quest_rewarded"])
            ),
        )
        duration = time.monotonic() - started
        episodes = memory.recent_episodes(limit=max_model_calls + 1)
        own_guid = f"0x{client.guid:016X}" if client.guid is not None else None
        died = any(
            event.get("guid") == own_guid and event.get("health") == 0
            for event in client.journal.query(["unit_changed"])
        )
        client_errors = len(client.journal.query(["unparsed", "client_error"]))
        reward_seen = bool(client.journal.query(["quest_rewarded"]))
        success, status = await _verify_quest(
            gm, database, character, timeout=10.0 if reward_seen else 0.0
        )
        metrics: dict[str, Any] = {
            "trial": trial_number,
            "character": character,
            "success": success,
            "quest_rewarded": bool(status and status["rewarded"] == 1),
            "experience": int(status["xp"]) if status else 0,
            "agent_reason": result.reason,
            "model_calls": result.model_calls,
            "policy_runs": result.policy_runs,
            "duration_seconds": round(duration, 3),
            "failed_policy_actions": sum(
                len(episode["report"].get("failed_actions", [])) for episode in episodes
            ),
            "policy_errors": sum(
                episode["report"].get("reason") == "error" for episode in episodes
            ),
            "client_errors": client_errors,
            "died": died,
            "inference": backend.usage_metrics(),
            "failures": [
                {
                    "action": action.get("action"),
                    "reason": action.get("reason"),
                }
                for episode in episodes
                for action in episode["report"].get("failed_actions", [])
            ][:20],
        }
    finally:
        try:
            if client is not None:
                await client.close()
        finally:
            try:
                if memory is not None:
                    memory.close()
            finally:
                if account is not None:
                    await _delete_account(gm, account)
                    await _wait_for_account_removal(database, account)

    if _anticheat_path(settings) is not None:
        await asyncio.sleep(1.0)
    metrics["account_removed"] = True
    metrics["anticheat_findings"] = _anticheat_findings(settings, account, log_start)
    return metrics


async def evaluate_starting_quest(
    settings: ServerSettings,
    inference: InferenceSettings,
    config: EvaluationConfig | None = None,
    *,
    backend: ModelBackend | None = None,
) -> dict:
    """Run bounded real-model starting-quest trials against VMaNGOS.

    Success is read from server state (`character_queststatus.rewarded` and
    `characters.xp`), never from the model's finish message.
    """
    config = config or EvaluationConfig()
    config.validate()
    gm = _admin_gm(settings)
    raw_backend = backend or OpenAICompatibleBackend(inference)
    try:
        ready = await raw_backend.complete(
            [{"role": "user", "content": "Reply with the single word ready."}]
        )
    except InferenceError as exc:
        raise EvaluationError(f"inference preflight failed: {exc}") from exc

    temporary: tempfile.TemporaryDirectory[str] | None = None
    if config.data_dir is None:
        temporary = tempfile.TemporaryDirectory(prefix="wowswarm-eval-")
        artifacts = Path(temporary.name)
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        artifacts = Path(config.data_dir).expanduser() / f"{stamp}-{secrets.token_hex(3)}"
        artifacts.mkdir(parents=True)

    database = _EvaluationDatabase(settings)
    started_at = datetime.now(UTC).isoformat()
    try:
        trials = []
        for number in range(1, config.trials + 1):
            trials.append(
                await _run_trial(
                    settings=settings,
                    gm=gm,
                    database=database,
                    raw_backend=raw_backend,
                    artifacts=artifacts,
                    trial_number=number,
                    max_model_calls=config.max_model_calls,
                )
            )
        return {
            "schema_version": 1,
            "scenario": STARTING_QUEST,
            "objective": {
                "quest_id": STARTING_QUEST_ID,
                "verification": "character_queststatus.rewarded = 1 and characters.xp > 0",
            },
            "model": {
                "requested": inference.model,
                "reported": ready.model or type(raw_backend).__name__,
                "base_url": inference.base_url,
            },
            "started_at": started_at,
            "artifacts_dir": str(artifacts) if config.data_dir is not None else None,
            "summary": aggregate_trials(trials),
            "trials": trials,
        }
    finally:
        database.close()
        if temporary is not None:
            temporary.cleanup()


def write_report(report: dict, path: str | Path) -> None:
    destination = Path(path).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
