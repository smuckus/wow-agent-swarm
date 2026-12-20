"""Isolated replay entry point. Installed separately from the live runtime."""

import asyncio
import builtins
import contextlib
import ctypes
import errno
import io
import json
import resource
import runpy
import sys
from types import MappingProxyType, SimpleNamespace


class Diverged(BaseException):
    """A requested operation differs from the recorded attempt."""


def restrict_process():
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))

    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    allow, deny = 0x7FFF0000, 0x00050000 | errno.EPERM
    rules = seccomp.seccomp_init(allow)
    if not rules:
        raise RuntimeError("could not initialize the replay syscall filter")
    try:
        for name in (
            "socket",
            "socketcall",
            "clone",
            "clone3",
            "fork",
            "vfork",
            "execve",
            "execveat",
            "ptrace",
            "process_vm_readv",
            "process_vm_writev",
            "unshare",
            "setns",
            "bpf",
            "io_uring_setup",
            "io_uring_enter",
            "io_uring_register",
        ):
            number = seccomp.seccomp_syscall_resolve_name(name.encode())
            if number >= 0 and seccomp.seccomp_rule_add(rules, deny, number, 0) != 0:
                raise RuntimeError(f"could not restrict replay syscall {name}")
        if seccomp.seccomp_load(rules) != 0:
            raise RuntimeError("could not load the replay syscall filter")
    finally:
        seccomp.seccomp_release(rules)


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    return value


class BoundedOutput(io.StringIO):
    def write(self, text):
        super().write(text[: max(0, 4096 - self.tell())])
        return len(text)


class Tape:
    def __init__(self, entries, pack, unpack):
        self.entries = entries
        self.offset = 0
        self.pack = pack
        self.unpack = unpack

    def take(self, operation, *args):
        if self.offset == len(self.entries):
            raise Diverged(f"unrecorded operation {operation}")
        name, *values = self.entries[self.offset]
        if name != operation or values[: len(args)] != [self.pack(arg) for arg in args]:
            raise Diverged(f"operation {self.offset + 1}: expected {name}, received {operation}")
        self.offset += 1
        return [self.unpack(value) for value in values[len(args) :]]

    def returned(self):
        if self.offset < len(self.entries) and self.entries[self.offset][0] == "raise":
            name, args = self.take("raise")
            error = getattr(builtins, name, None)
            if not isinstance(error, type) or not issubclass(error, Exception):
                raise Diverged(f"unsupported recorded exception {name}")
            raise error(*args)
        [result] = self.take("return")
        return result


class ReplayContext:
    def __init__(self, tape, inputs, cause):
        self.inputs = MappingProxyType(inputs)
        self.cause = SimpleNamespace(**freeze(cause)) if cause is not None else None
        self._tape = tape

    def snapshot(self, **options):
        [snapshot] = self._tape.take("snapshot", options)
        return snapshot

    async def action(self, name, *args, **kwargs):
        self._tape.take("action", name, args, kwargs)
        return self._tape.returned()

    def can_call(self, ref, **inputs):
        [eligible] = self._tape.take("can_call", ref, inputs)
        return eligible

    async def call(self, ref, **inputs):
        self._tape.take("call", ref, inputs)
        return self._tape.returned()

    def log(self, message):
        self._tape.take("log", message)
        print(message)


async def replay(request, protocol):
    tape = Tape(request["entries"], protocol["pack"], protocol["unpack"])
    output = BoundedOutput()
    try:
        inputs, cause, initial = tape.take("start")
        context = ReplayContext(tape, inputs, cause)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            namespace = protocol["bind_source"](request["source"])
            precondition = namespace.get("precondition")
            if precondition is not None and not precondition(initial, context.cause):
                raise Diverged("the recorded start precondition is no longer satisfied")
            try:
                result = await namespace["run"](context)
                if not isinstance(result, protocol["SkillResult"]):
                    raise TypeError("skills must return a SkillResult")
                statuses = {
                    "done": "skill_completed",
                    "progress": "skill_progress",
                    "needs_replan": "skill_needs_replan",
                }
                observed = {"kind": statuses[result.status], "reason": result.reason, "error": None}
            except Exception as exc:
                observed = {"kind": "skill_failed", "reason": str(exc), "error": type(exc).__name__}
            [expected] = tape.take("finish")
            if tape.offset != len(tape.entries) or observed != expected:
                raise Diverged("the replay outcome or number of operations differs")
        return {"matched": True, "outcome": observed, "detail": None, "log": output.getvalue()}
    except Diverged as exc:
        return {"matched": False, "outcome": None, "detail": str(exc), "log": output.getvalue()}


def main():
    request = json.load(sys.stdin)
    protocol = runpy.run_path("/protocol.py")
    # Initialize asyncio's local socketpair before locking down the worker.
    with asyncio.Runner() as runner:
        runner.get_loop()
        restrict_process()
        result = runner.run(replay(request, protocol))
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
