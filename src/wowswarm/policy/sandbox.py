"""The policy process: runs one policy against a proxy `g` (REQUIREMENTS.md R26, R27).

This file is standalone. The host runs it as `python -I -S sandbox.py` with an empty
environment and talks to it over stdin/stdout, one Python literal per line (decoded
with `ast.literal_eval`, never `eval` or pickle). It imports nothing from wowswarm,
so the policy process never holds a client, credentials or a connection.

Protections, aimed at accidental damage (runaway loops, memory, stray file or
network use) rather than a determined attacker:
- load-time checks: imports only from SAFE_MODULES (given as proxies without their
  submodules), no names or attributes starting with an underscore, none of
  DENIED_NAMES or DENIED_ATTRIBUTES; only SAFE_BUILTINS_NAMES exist at run time;
- resource limits: CPU time, address space, no file writes, no new processes, and no
  new file descriptors, so no files or sockets can be opened once the policy loads.

Messages from host: {"type": "start", ...} once, then {"type": "reply", "id", "value"}
or {"type": "reply", "id", "error"}. Messages to host: {"type": "call", "id",
"method", "args", "kwargs"}, {"type": "log", "message"}, and finally
{"type": "exit", "reason": "finished" | "error", "result" | "error"}.
"""

import ast
import asyncio
import bisect
import builtins
import collections
import functools
import heapq
import itertools
import json
import linecache
import math
import os
import random
import re
import resource
import select
import statistics
import sys
import time
import traceback
import types

# Imported before the file-descriptor limit applies; exposed only as proxies.
SAFE_MODULES = {
    m.__name__: m
    for m in (bisect, collections, functools, heapq, itertools, json, math, random, re, statistics)
}

DENIED_NAMES = frozenset(
    [
        "breakpoint",
        "compile",
        "delattr",
        "dir",
        "eval",
        "exec",
        "getattr",
        "globals",
        "help",
        "input",
        "locals",
        "memoryview",
        "open",
        "setattr",
        "vars",
    ]
)

# Frame and code attributes lead from any generator or coroutine back to the host
# runtime's globals, without an underscore in sight.
DENIED_ATTRIBUTES = frozenset(
    [
        "ag_code",
        "ag_frame",
        "cr_await",
        "cr_code",
        "cr_frame",
        "f_back",
        "f_builtins",
        "f_code",
        "f_globals",
        "f_locals",
        "gi_code",
        "gi_frame",
        "gi_yieldfrom",
        "tb_frame",
        "tb_next",
    ]
)

SAFE_BUILTINS_NAMES = [
    "abs",
    "all",
    "any",
    "ascii",
    "bin",
    "bool",
    "bytes",
    "callable",
    "chr",
    "classmethod",
    "complex",
    "dict",
    "divmod",
    "enumerate",
    "filter",
    "float",
    "format",
    "frozenset",
    "hash",
    "hasattr",
    "hex",
    "id",
    "int",
    "isinstance",
    "issubclass",
    "iter",
    "len",
    "list",
    "map",
    "max",
    "min",
    "next",
    "object",
    "oct",
    "ord",
    "pow",
    "property",
    "range",
    "repr",
    "reversed",
    "round",
    "set",
    "slice",
    "sorted",
    "staticmethod",
    "str",
    "sum",
    "super",
    "tuple",
    "type",
    "zip",
]

POLICY_FILE = "<policy>"
MAX_RESULT_REPR = 10_000


class PolicyLoadError(Exception):
    """The policy source was rejected before it ran."""


class GameError(Exception):
    """The host could not carry out a `g` call (not a failed action: those return a
    result with "result": "failed")."""


def check_source(source, entry="policy"):
    """Parse and check policy source; return the AST or raise PolicyLoadError."""
    try:
        tree = ast.parse(source, POLICY_FILE)
    except SyntaxError as exc:
        raise PolicyLoadError(f"line {exc.lineno}: syntax error: {exc.msg}") from None
    problems = []

    def bad(node, message):
        problems.append((node.lineno, f"line {node.lineno}: {message}"))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in SAFE_MODULES:
                    bad(node, f"import of {alias.name!r} is not allowed")
        elif isinstance(node, ast.ImportFrom):
            if node.level or node.module not in SAFE_MODULES:
                bad(node, f"import from {node.module!r} is not allowed")
            for alias in node.names:
                if alias.name.startswith("_") or alias.name == "*":
                    bad(node, f"importing {alias.name!r} is not allowed")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            bad(node, f"attribute {node.attr!r} is not allowed (no names starting with _)")
        elif isinstance(node, ast.Attribute) and node.attr in DENIED_ATTRIBUTES:
            bad(node, f"attribute {node.attr!r} is not allowed")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                bad(node, f"name {node.id!r} is not allowed")
            elif node.id in DENIED_NAMES:
                bad(node, f"{node.id}() is not available in policies")
        elif isinstance(node, ast.MatchClass):
            for attr in node.kwd_attrs:
                if attr.startswith("_"):
                    bad(node, f"attribute {attr!r} is not allowed")
    if problems:
        raise PolicyLoadError("\n".join(text for _, text in sorted(problems)))
    defined = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef)]
    if not any(isinstance(n, ast.AsyncFunctionDef) and n.name == entry for n in defined):
        raise PolicyLoadError(f"the policy must define `async def {entry}(g, ...)`")
    return tree


def _module_proxy(module):
    """A module's public, non-module attributes: `json.codecs` and the like stay out."""
    proxy = types.SimpleNamespace(
        **{
            name: value
            for name, value in vars(module).items()
            if not name.startswith("_") and not isinstance(value, types.ModuleType)
        }
    )
    return proxy


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name not in SAFE_MODULES:
        raise ImportError(f"import of {name!r} is not allowed")
    return _module_proxy(SAFE_MODULES[name])


class _Channel:
    """Line-oriented literal messages; replies can be awaited or waited for in a block."""

    def __init__(self, fd_in, fd_out):
        self.fd_in = fd_in
        self.fd_out = fd_out
        self.buffer = b""
        self.eof = False
        self.next_id = 0
        self.pending = {}  # id -> Future (async calls)
        self.ready = {}  # id -> reply received outside a pending future (sync calls)
        self.inbox = []  # other messages from the host

    def send(self, message):
        data = (repr(message) + "\n").encode()
        while data:
            data = data[os.write(self.fd_out, data) :]

    def _lines(self):
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            yield ast.literal_eval(line.decode())

    def _read(self, block):
        if block:
            select.select([self.fd_in], [], [])
        try:
            chunk = os.read(self.fd_in, 65536)
        except BlockingIOError:
            return
        if not chunk:
            self.eof = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(GameError("the host closed the connection"))
            return
        self.buffer += chunk
        for message in self._lines():
            if message.get("type") != "reply":
                self.inbox.append(message)
                continue
            future = self.pending.pop(message["id"], None)
            if future is None:
                self.ready[message["id"]] = message
            elif not future.done():
                future.set_result(message)

    def on_readable(self):
        self._read(block=False)

    def wait_line(self):
        """The start message, read before the event loop exists."""
        while not self.inbox:
            if self.eof:
                raise SystemExit(0)
            self._read(block=True)
        return self.inbox.pop(0)

    def call_sync(self, method, args, kwargs):
        id_ = self._request(method, args, kwargs)
        while id_ not in self.ready:
            if self.eof:
                raise GameError("the host closed the connection")
            self._read(block=True)
        return _unwrap(self.ready.pop(id_))

    async def call(self, method, args, kwargs):
        future = asyncio.get_running_loop().create_future()
        id_ = self._request(method, args, kwargs)
        self.pending[id_] = future
        return _unwrap(await future)

    def _request(self, method, args, kwargs):
        self.next_id += 1
        self.send(
            {
                "type": "call",
                "id": self.next_id,
                "method": method,
                "args": list(args),
                "kwargs": dict(kwargs),
            }
        )
        return self.next_id


def _unwrap(reply):
    if "error" in reply:
        raise GameError(reply["error"])
    return reply.get("value")


def _make_game(channel, snapshots, sync_methods, async_methods, deadline):
    """Build the policy's `g`: every attribute crosses the process boundary."""
    namespace = {"__slots__": ()}

    def snapshot(name):
        return property(lambda self: channel.call_sync(name, (), {}), doc=f"g.{name}")

    def time_remaining(self):
        return max(0.0, deadline - time.monotonic())

    def sync_method(name):
        def method(self, *args, **kwargs):
            return channel.call_sync(name, args, kwargs)

        method.__name__ = name
        return method

    def async_method(name):
        async def method(self, *args, **kwargs):
            return await channel.call(name, args, kwargs)

        method.__name__ = name
        return method

    def log(self, message):
        channel.send({"type": "log", "message": str(message)})

    async def sleep(self, seconds):
        if not isinstance(seconds, int | float) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("sleep duration must be a finite, nonnegative number")
        await asyncio.sleep(seconds)

    for name in snapshots:
        namespace[name] = snapshot(name)
    for name in sync_methods:
        namespace[name] = sync_method(name)
    for name in async_methods:
        namespace[name] = async_method(name)
    namespace["log"] = log
    namespace["sleep"] = sleep
    namespace["time_remaining"] = property(
        time_remaining, doc="seconds remaining before this policy's wall timeout"
    )
    namespace["__repr__"] = lambda self: "<g>"
    return type("Game", (), namespace)()


def _builtins(game):
    safe = {name: getattr(builtins, name) for name in SAFE_BUILTINS_NAMES}
    for name, value in vars(builtins).items():
        if isinstance(value, type) and issubclass(value, BaseException):
            safe[name] = value
    safe["GameError"] = GameError
    safe["__build_class__"] = builtins.__build_class__
    safe["__import__"] = _safe_import
    safe["print"] = lambda *args, sep=" ", **_: game.log(sep.join(str(a) for a in args))
    return safe


def _limit(cpu_seconds, memory_mb):
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    memory = memory_mb * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    # No descriptor beyond those already open: no files, sockets or pipes. A new
    # descriptor takes the lowest free number, so the limit is that number.
    lowest_free = 0
    while True:
        try:
            os.fstat(lowest_free)
        except OSError:
            break
        lowest_free += 1
    resource.setrlimit(resource.RLIMIT_NOFILE, (lowest_free, lowest_free))


def _policy_traceback(exc):
    """The exception with only the policy's own frames, so it reads as the agent's code."""
    tb = traceback.TracebackException.from_exception(exc, capture_locals=False)
    tb.stack = traceback.StackSummary.from_list(
        [frame for frame in tb.stack if frame.filename == POLICY_FILE]
    )
    tb.__cause__ = tb.__context__ = None
    return "".join(tb.format())


def _encode_result(value):
    text = repr(value)
    try:
        ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return {"repr": text[:MAX_RESULT_REPR]}
    if len(text) > MAX_RESULT_REPR:
        return {"repr": text[:MAX_RESULT_REPR]}
    return {"value": text}


def main():
    # The protocol gets private copies of stdin/stdout; fd 1 then points at stderr so
    # nothing else can write into the protocol stream.
    fd_in, fd_out = os.dup(0), os.dup(1)
    os.dup2(2, 1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdout = sys.stderr
    channel = _Channel(fd_in, fd_out)
    start = channel.wait_line()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    os.set_blocking(fd_in, False)
    loop.add_reader(fd_in, channel.on_readable)
    _limit(start["cpu_seconds"], start["memory_mb"])

    def finish(message):
        channel.send({"type": "exit", **message})

    entry = start.get("entry", "policy")
    try:
        tree = check_source(start["source"], entry)
        source = start["source"]
        linecache.cache[POLICY_FILE] = (len(source), None, source.splitlines(True), POLICY_FILE)
        deadline = time.monotonic() + max(0.0, float(start.get("timeout", 60.0)))
        game = _make_game(
            channel,
            start["snapshots"],
            start["sync_methods"],
            start["async_methods"],
            deadline,
        )
        namespace = {"__builtins__": _builtins(game), "__name__": "policy"}
        exec(compile(tree, POLICY_FILE, "exec"), namespace)
        policy = namespace[entry]
    except PolicyLoadError as exc:
        return finish({"reason": "error", "error": f"policy rejected:\n{exc}"})
    except BaseException as exc:  # errors while running the module's top level
        return finish({"reason": "error", "error": _policy_traceback(exc)})

    try:
        result = loop.run_until_complete(policy(game, **start.get("params", {})))
    except BaseException as exc:  # SystemExit and the like are policy errors too
        try:
            error = _policy_traceback(exc)
        except MemoryError:
            error = f"{type(exc).__name__}: the policy ran out of memory"
        return finish({"reason": "error", "error": error})
    finish({"reason": "finished", **_encode_result(result)})


if __name__ == "__main__":
    main()
