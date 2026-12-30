"""One public, read-only summary of the fleet's currently admitted model call."""

import json
import os
import time
from contextlib import ExitStack, contextmanager, suppress
from tempfile import NamedTemporaryFile


def blocker(focus, signals=()):
    parts = [focus.get(key) for key in ("quest", "subject", "reason")]
    summary = " · ".join(dict.fromkeys(str(p) for p in parts if p))
    return (summary or ", ".join(focus.get("signals") or signals) or "Stalled progress").replace(
        "_", " "
    )


def message(row):
    if row["phase"] == "answer":
        return f"Answering {row['peer']}", row["question"]
    if row["phase"] == "interpret":
        return f"Reading {row['peer']}", row["reply"]
    peer = next(iter(row["audience"].values())) if row["channel"] == "whisper" else "nearby"
    return f"Asking {peer}", blocker(row["objective"]["focus"]) if row.get("help") else row["item"]


@contextmanager
def reporting(path, name, model, task, detail):
    """Publish atomically. The lock disappears even if the worker is killed."""
    import fcntl

    with ExitStack() as stack:
        handle = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(
                NamedTemporaryFile(dir=path.parent, mode="w", delete=False)
            )
            fcntl.flock(handle, fcntl.LOCK_EX)
            json.dump(
                dict(
                    name=name,
                    model=model,
                    task=task,
                    detail=" ".join(detail.split())[:240],
                    started=time.monotonic(),
                ),
                handle,
            )
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.replace(handle.name, path)
        except OSError:
            if handle:
                with suppress(OSError):
                    os.unlink(handle.name)
            yield
            return
        try:
            yield
        finally:
            with suppress(OSError):
                if os.path.samefile(handle.fileno(), path):
                    path.unlink()


def current(path):
    if path is None:
        return None
    import fcntl

    try:
        with path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                row = json.load(handle)
                row["seconds"] = int(time.monotonic() - row.pop("started"))
                return row
    except (OSError, ValueError):
        pass
    return None
