"""Run beside the approved SoloCraft Windows session helper from WSL."""

import argparse
import fcntl
import json
import os
import shlex
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
VIEWER_STATUS = "http://127.0.0.1:8091/api/viewer"
RELAY = "wowswarm-viewer-stream-1"


def read_viewer_password():
    values = {}
    keys = {"WOWSWARM_STREAM_VIEWER_ACCOUNT", "WOWSWARM_STREAM_VIEWER_PASSWORD"}
    for line in (ROOT / ".env").read_text().splitlines():
        key, separator, raw = line.partition("=")
        if separator and key in keys:
            fields = shlex.split(raw, comments=True)
            if len(fields) == 1:
                values[key] = fields[0]
    password = values.get("WOWSWARM_STREAM_VIEWER_PASSWORD", "")
    if (
        values.get("WOWSWARM_STREAM_VIEWER_ACCOUNT") != "SWARMSTREAM"
        or not 0 < len(password) <= 64
        or not all(32 <= ord(char) <= 126 for char in password)
    ):
        raise ValueError("A dedicated Swarmstream credential is required.")
    return password


def relay(*args):
    return subprocess.run(
        ["docker", *args, RELAY], check=True, capture_output=True, text=True, timeout=15
    ).stdout.strip()


def viewer_connected():
    try:
        with urlopen(VIEWER_STATUS, timeout=3) as response:
            return json.load(response).get("viewer_connected") is True
    except (OSError, ValueError):
        return None


def monitor(start_helper):
    script = subprocess.check_output(
        ["wslpath", "-w", str(ROOT / "scripts/solocraft-viewer-helper.ps1")], text=True
    ).strip()
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        script,
        "-Action",
    ]

    def run_helper(action, password=None):
        input_args = (
            {"stdin": subprocess.DEVNULL} if password is None else {"input": password + "\n"}
        )
        return subprocess.run(
            [*command, action], **input_args, capture_output=True, text=True, timeout=34
        )

    stopping = False

    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    if start_helper:
        subprocess.run([*command, "start"], check=True)

    next_keepalive = 0
    next_retry = 0
    attempts = 0
    previous_state = None
    resume_relay = False
    entered_world = False
    while not stopping:
        screen = run_helper("screen-status")
        if screen.returncode == 20:
            print("The SoloCraft helper has stopped. Reconnect monitor exiting.", flush=True)
            return
        state = screen.stdout.strip() if screen.returncode == 0 else "unknown"
        now = time.monotonic()
        connected = viewer_connected()
        in_world = state == "world" or (state == "unknown" and connected)
        if resume_relay and entered_world and state == "world" and previous_state == "world":
            try:
                relay("start")
            except (OSError, subprocess.SubprocessError):
                print("Could not resume the LAN relay. It will be retried.", flush=True)
            else:
                resume_relay = False
                print("The dedicated viewer is back in world. LAN relay resumed.", flush=True)

        recover = state in {"login", "closed"} and state == previous_state
        if (recover and now >= next_retry) or (
            state == "characters" and (now >= next_retry or state != previous_state)
        ):
            try:
                if recover:
                    entered_world = False
                    password = read_viewer_password()
                    if relay("inspect", "-f", "{{.State.Running}}") == "true":
                        resume_relay = True
                        relay("stop", "--timeout", "2")
                    if relay("inspect", "-f", "{{.State.Running}}") != "false":
                        raise RuntimeError("The LAN relay could not be paused.")
                    result = run_helper("recover", password)
                else:
                    result = run_helper("enter-world")
            except subprocess.TimeoutExpired:
                print("The SoloCraft recovery request timed out.", flush=True)
                return
            except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError):
                print("The dedicated SoloCraft recovery could not start.", flush=True)
            else:
                if result.returncode == 20:
                    return
                if not recover and result.returncode == 0:
                    entered_world = True
                print(
                    (
                        "SoloCraft submitted sign-in."
                        if recover
                        else "SoloCraft submitted Enter World."
                    )
                    if result.returncode == 0
                    else "SoloCraft reconnect did not complete.",
                    flush=True,
                )
            attempts += 1
            next_retry = time.monotonic() + (300 if attempts >= 3 else 25)
            if attempts >= 3:
                attempts = 0
        elif in_world and now >= next_keepalive:
            run_helper("keepalive")
            next_keepalive = now + 45
            attempts = 0
            next_retry = 0
        previous_state = state
        time.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-helper", action="store_true", help="launch the dedicated Windows viewer helper"
    )
    options = parser.parse_args()
    lock_path = Path(tempfile.gettempdir()) / f"wowswarm-solocraft-reconnect-{os.getuid()}.lock"
    with os.fdopen(
        os.open(lock_path, os.O_CREAT | os.O_NOFOLLOW | os.O_WRONLY, 0o600), "w"
    ) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("The SoloCraft reconnect monitor is already running.") from None
        monitor(options.start_helper)
