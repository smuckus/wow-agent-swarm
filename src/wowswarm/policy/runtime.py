"""Run a policy in its own sandboxed process and report how it ended (R26, R27).

    run = await start_policy(GameAPI(client), source, timeout=60)
    ...                      # run.interrupt() when something needs the agent
    report = await run.wait()

The policy process (`sandbox.py`) gets only a proxy `g`; each call crosses the
process boundary and goes through `GameAPI.dispatch`, which accepts only the
allowlisted methods and snapshots. The report says why the policy ended
(finished, error, timeout or interrupted) and carries its return value, its
traceback, its `g.log()`/`print()` lines and every failed action with the reason.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import math
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from wowswarm.policy.api import METHODS, SNAPSHOTS, GameAPI

SANDBOX = Path(__file__).with_name("sandbox.py")
FAILED_RESULTS = frozenset(["failed", "no_path"])
MAX_MESSAGE = 1 << 20
MAX_LOG_LINE = 500
STDERR_TAIL = 4000

# Handled inside the policy process itself.
_LOCAL = frozenset(["log", "sleep"])


@dataclass(frozen=True)
class Limits:
    timeout: float = 60.0  # wall-clock seconds
    cpu_seconds: int = 15
    memory_mb: int = 256
    max_log_lines: int = 200
    max_failed_actions: int = 100


@dataclass
class PolicyReport:
    reason: str  # "finished", "error", "timeout" or "interrupted"
    detail: str = ""  # why it was interrupted or timed out
    result: Any = None  # the policy's return value, if it finished
    error: str | None = None  # traceback limited to the policy's own lines
    logs: list[str] = field(default_factory=list)
    failed_actions: list[dict] = field(default_factory=list)
    dropped_logs: int = 0
    dropped_failed_actions: int = 0
    duration: float = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


def _plain(value: Any) -> Any:
    """Data the policy process can decode with `ast.literal_eval`."""
    if value is None or isinstance(value, bool | int | str | bytes):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {_plain(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, set | frozenset):
        return {_plain(v) for v in value}
    return str(value)


def _signatures() -> dict[str, list[str]]:
    async_methods = sorted(
        m for m in METHODS - _LOCAL if inspect.iscoroutinefunction(getattr(GameAPI, m))
    )
    sync_methods = sorted(METHODS - _LOCAL - set(async_methods))
    return {
        "snapshots": sorted(SNAPSHOTS),
        "sync_methods": sync_methods,
        "async_methods": async_methods,
    }


class PolicyRun:
    """One running policy. Create with `start_policy`."""

    def __init__(self, g: GameAPI, limits: Limits) -> None:
        self.g = g
        self.limits = limits
        self.report: PolicyReport | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._interrupt = asyncio.Event()
        self._interrupt_detail = ""
        self._exit: dict | None = None
        self._calls: set[asyncio.Task] = set()
        self._logs: list[str] = []
        self._failed: list[dict] = []
        self._dropped_logs = 0
        self._dropped_failed = 0
        self._stderr = b""
        self._task: asyncio.Task | None = None

    def interrupt(self, detail: str = "") -> None:
        """End the policy now; the report's reason will be "interrupted"."""
        self._interrupt_detail = detail
        self._interrupt.set()

    async def wait(self) -> PolicyReport:
        assert self._task is not None
        return await asyncio.shield(self._task)

    async def _start(self, source: str, entry: str, params: dict) -> None:
        self._process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            str(SANDBOX),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={},
            cwd="/",
            limit=MAX_MESSAGE,
            start_new_session=True,
        )
        self._send(
            {
                "type": "start",
                "source": source,
                "entry": entry,
                "params": _plain(params),
                "cpu_seconds": self.limits.cpu_seconds,
                "memory_mb": self.limits.memory_mb,
                "timeout": self.limits.timeout,
                **_signatures(),
            }
        )
        self._task = asyncio.create_task(self._supervise())

    def _send(self, message: dict) -> None:
        assert self._process is not None and self._process.stdin is not None
        if not self._process.stdin.is_closing():
            with contextlib.suppress(ConnectionError):  # the policy already ended
                self._process.stdin.write((repr(message) + "\n").encode())

    async def _supervise(self) -> PolicyReport:
        began = time.monotonic()
        serve = asyncio.create_task(self._serve())
        stderr = asyncio.create_task(self._read_stderr())
        interrupted = asyncio.create_task(self._interrupt.wait())
        reason, detail, error, result = "error", "", None, None
        try:
            done, _ = await asyncio.wait(
                {serve, interrupted},
                timeout=self.limits.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if serve in done:
                protocol_error = serve.result()
                await self._process.wait()
                await stderr
                if self._exit is not None:
                    reason = self._exit["reason"]
                    error = self._exit.get("error")
                    result = self._decode_result(self._exit)
                elif self._process.returncode == -signal.SIGXCPU:
                    reason, detail = "timeout", f"CPU time limit ({self.limits.cpu_seconds} s)"
                else:
                    error = protocol_error or (
                        f"the policy process ended unexpectedly "
                        f"(exit code {self._process.returncode})"
                    )
                    tail = self._stderr.decode(errors="replace").strip()
                    if tail:
                        error += "\n" + tail
            elif interrupted in done:
                reason, detail = "interrupted", self._interrupt_detail
            else:
                reason, detail = "timeout", f"time limit ({self.limits.timeout:g} s)"
        finally:
            await self._stop(serve, stderr, interrupted)
        self.report = PolicyReport(
            reason=reason,
            detail=detail,
            result=result,
            error=error,
            logs=self._logs,
            failed_actions=self._failed,
            dropped_logs=self._dropped_logs,
            dropped_failed_actions=self._dropped_failed,
            duration=round(time.monotonic() - began, 3),
        )
        return self.report

    async def _stop(self, *tasks: asyncio.Task) -> None:
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.kill()
            await self._process.wait()
        # Host calls still running for the policy (a move, a cast) end with it.
        for task in [*self._calls, *tasks]:
            task.cancel()
        await asyncio.gather(*self._calls, *tasks, return_exceptions=True)

    def _decode_result(self, message: dict) -> Any:
        if "value" in message:
            return ast.literal_eval(message["value"])
        return message.get("repr")

    async def _read_stderr(self) -> None:
        assert self._process.stderr is not None
        while chunk := await self._process.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-STDERR_TAIL:]

    async def _serve(self) -> str | None:
        """Handle the policy's messages until it exits; return a protocol error, if any."""
        stdout = self._process.stdout
        assert stdout is not None
        while True:
            try:
                line = await stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                return f"the policy sent a message over {MAX_MESSAGE} bytes"
            if not line:
                return None
            try:
                message = ast.literal_eval(line.decode())
                kind = message["type"]
            except Exception:  # noqa: BLE001 - anything malformed ends the policy
                return "the policy process sent a malformed message"
            if kind == "call":
                task = asyncio.create_task(self._call(message))
                self._calls.add(task)
                task.add_done_callback(self._calls.discard)
            elif kind == "log":
                self._log(str(message.get("message", "")))
            elif kind == "exit":
                self._exit = message

    def _log(self, message: str) -> None:
        self.g.log(message)
        if len(self._logs) < self.limits.max_log_lines:
            self._logs.append(message[:MAX_LOG_LINE])
        else:
            self._dropped_logs += 1

    async def _call(self, message: dict) -> None:
        id_ = message.get("id")
        method = message.get("method")
        args, kwargs = message.get("args", []), message.get("kwargs", {})
        try:
            value = await self.g.dispatch(method, args, kwargs)
        except Exception as exc:  # noqa: BLE001 - reported to the policy as GameError
            reply = {"type": "reply", "id": id_, "error": f"{type(exc).__name__}: {exc}"}
            self._record_failure(
                method, args, kwargs, {"result": "failed", "reason": "error", "detail": str(exc)}
            )
        else:
            if isinstance(value, dict) and value.get("result") in FAILED_RESULTS:
                self._record_failure(method, args, kwargs, value)
            reply = {"type": "reply", "id": id_, "value": _plain(value)}
        self._send(reply)

    def _record_failure(self, method, args, kwargs, value: dict) -> None:
        if len(self._failed) >= self.limits.max_failed_actions:
            self._dropped_failed += 1
            return
        call = {"action": method, "args": _plain(args)}
        if kwargs:
            call["kwargs"] = _plain(kwargs)
        self._failed.append({**call, **_plain(value)})


async def start_policy(
    g: GameAPI,
    source: str,
    *,
    entry: str = "policy",
    params: dict | None = None,
    limits: Limits | None = None,
    timeout: float | None = None,
) -> PolicyRun:
    """Start `async def <entry>(g, **params)` from `source` in a new policy process."""
    limits = limits or Limits()
    if timeout is not None:
        limits = Limits(**{**asdict(limits), "timeout": timeout})
    run = PolicyRun(g, limits)
    await run._start(source, entry, params or {})
    return run


async def run_policy(g: GameAPI, source: str, **options) -> PolicyReport:
    """Start a policy and wait for its report."""
    return await (await start_policy(g, source, **options)).wait()
