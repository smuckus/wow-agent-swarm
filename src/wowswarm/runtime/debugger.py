"""Replay failed source-backed skills in an offline Linux sandbox."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from .library import SkillLibrary, SkillRef


class SandboxError(RuntimeError):
    """Replay isolation or execution failed."""


@dataclass(frozen=True, slots=True)
class ReplayReport:
    ref: SkillRef
    attempt_id: str
    matched: bool
    outcome: dict | None
    detail: str | None
    log: str


class SkillDebugger:
    """Read recorded failures without connecting to the live game."""

    def __init__(self, library: SkillLibrary) -> None:
        self._library = library

    def replay(self, attempt_id: str) -> ReplayReport:
        capture = self._library.replay(attempt_id)
        payload = json.dumps({"source": capture.source, "entries": capture.entries}).encode()
        with TemporaryFile() as output, TemporaryFile() as errors:
            try:
                run = subprocess.run(
                    self._command(),
                    input=payload,
                    stdout=output,
                    stderr=errors,
                    env={},
                    timeout=5,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise SandboxError("replay exceeded the sandbox wall time") from exc
            except OSError as exc:
                raise SandboxError("could not start the offline replay sandbox") from exc
            if run.returncode != 0:
                errors.seek(0)
                detail = errors.read(2048).decode(errors="replace").strip()
                raise SandboxError(detail or f"replay worker exited with status {run.returncode}")
            output.seek(0)
            try:
                result = json.loads(output.read(65536))
                return ReplayReport(capture.ref, attempt_id, **result)
            except (ValueError, TypeError) as exc:
                raise SandboxError("replay worker returned an invalid report") from exc

    @staticmethod
    def _command() -> list[str]:
        bubblewrap = shutil.which("bwrap") if sys.platform == "linux" else None
        if bubblewrap is None:
            raise SandboxError("offline replay requires Linux and bubblewrap")
        package = Path(__file__).parent
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        command = [
            bubblewrap,
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--cap-drop",
            "ALL",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--ro-bind",
            str(Path(sys.executable).resolve()),
            "/python/bin/python",
            "--ro-bind",
            sysconfig.get_path("stdlib"),
            f"/python/lib/{version}",
            "--ro-bind",
            str(package / "replay_worker.py"),
            "/replay.py",
            "--ro-bind",
            str(package / "replay_protocol.py"),
            "/protocol.py",
            "--ro-bind-try",
            "/usr/lib",
            "/usr/lib",
            "--ro-bind-try",
            "/usr/lib64",
            "/usr/lib64",
        ]
        for base in ("/lib", "/lib64"):
            path = Path(base)
            if path.is_symlink():
                command.extend(("--symlink", str(path.readlink()), base))
            elif path.is_dir():
                command.extend(("--ro-bind", base, base))
        library = sysconfig.get_config_var("LDLIBRARY")
        if library and sysconfig.get_config_var("Py_ENABLE_SHARED"):
            source = Path(sysconfig.get_config_var("LIBDIR")) / library
            if source.exists():
                command.extend(("--ro-bind", str(source), f"/python/lib/{library}"))
        command.extend(
            (
                "--dev",
                "/dev",
                "--remount-ro",
                "/",
                "--chdir",
                "/",
                "--",
                "/python/bin/python",
                "-I",
                "-S",
                "-B",
                "/replay.py",
            )
        )
        return command
