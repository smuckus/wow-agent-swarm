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
RELAY = "wowswarm-viewer-stream-1"
VIEWER_STATUS = "http://127.0.0.1:8091/api/viewer"


def read_password():
    values = {}
    for line in (ROOT / ".env").read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and key in {"WOWSWARM_GM_ACCOUNT", "WOWSWARM_GM_PASSWORD"}:
            fields = shlex.split(value, comments=True)
            if len(fields) == 1:
                values[key] = fields[0]
    password = values.get("WOWSWARM_GM_PASSWORD", "")
    if (
        values.get("WOWSWARM_GM_ACCOUNT", "").casefold() != "gamemaster"
        or not 0 < len(password) <= 64
        or not all(32 <= ord(char) <= 126 for char in password)
    ):
        raise ValueError("The dedicated SoloCraft login is missing or invalid.")
    return password


def relay(*args):
    return subprocess.run(
        ["docker", *args, RELAY], check=True, capture_output=True, text=True, timeout=15
    ).stdout.strip()


def login(run_helper):
    password = read_password()
    was_running = relay("inspect", "-f", "{{.State.Running}}") == "true"
    resume = True
    try:
        if was_running:
            relay("stop", "--time", "2")
        if relay("inspect", "-f", "{{.State.Running}}") != "false":
            raise RuntimeError("The LAN relay could not be paused.")
        try:
            return run_helper("login", password + "\n")
        except subprocess.TimeoutExpired:
            # A request that never returned may still be typing. Leave the feed paused.
            resume = False
            raise
    finally:
        if was_running and resume:
            relay("start")


def viewer_connected():
    try:
        with urlopen(VIEWER_STATUS, timeout=3) as response:
            return json.load(response).get("viewer_connected") is True
    except (OSError, ValueError):
        return False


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

    def run_helper(action, data=None):
        return subprocess.run(
            [*command, action], input=data, capture_output=True, text=True, timeout=34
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
    while not stopping:
        screen = run_helper("screen-status")
        if screen.returncode == 20:
            print("The SoloCraft helper has stopped. Reconnect monitor exiting.", flush=True)
            return
        state = screen.stdout.strip() if screen.returncode == 0 else "unknown"
        now = time.monotonic()
        if state in {"login", "characters"} and now >= next_retry:
            try:
                result = login(run_helper) if state == "login" else run_helper("enter-world")
            except subprocess.TimeoutExpired:
                print(
                    "A reconnect command timed out. Check the LAN relay before resuming playback.",
                    flush=True,
                )
                return
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError):
                print(
                    "SoloCraft reconnect could not start. Check the credentials and LAN relay.",
                    flush=True,
                )
            else:
                if result.returncode == 20:
                    return
                print(
                    "SoloCraft submitted Enter World."
                    if result.returncode == 0
                    else "SoloCraft reconnect did not complete.",
                    flush=True,
                )
            attempts += 1
            next_retry = time.monotonic() + (300 if attempts >= 3 else 25)
            if attempts >= 3:
                attempts = 0
        elif state == "unknown" and now >= next_keepalive and viewer_connected():
            run_helper("keepalive")
            next_keepalive = now + 45
            attempts = 0
            next_retry = 0
        time.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-helper", action="store_true", help="open the one-time Windows approval prompt"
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
