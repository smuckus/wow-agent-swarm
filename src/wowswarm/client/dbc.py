"""Resolve local client data once per event-loop turn."""

import asyncio
import os
import threading
from pathlib import Path

_DIRECTORIES = ("mangosd/extracted-data/5875/dbc", "extracted-data/5875/dbc", "5875/dbc")
_local = threading.local()


def _version(filename, root, override):
    if override:
        path = Path(override)
    elif root:
        for directory in _DIRECTORIES:
            path = Path(root) / directory / filename
            if path.is_file():
                break
        else:
            return None
    else:
        return None
    try:
        return path.resolve(), path.stat().st_mtime_ns
    except OSError:
        return None


def dbc_version(filename: str, data_dir: str | None) -> tuple[Path, int] | None:
    """Reuse static metadata across a burst of lookups, never mutable player data.

    A single spellbook read can ask for the same DBC hundreds of times.
    Check the path and mtime again on the next tick. Synchronous tools
    that replace files between calls still see changes immediately.
    """
    root = data_dir or os.environ.get("WOWSWARM_DATA_DIR")
    override = os.environ.get("WOWSWARM_SPELL_DBC") if filename == "Spell.dbc" else None
    key = (filename, root, override)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _version(*key)
    if getattr(_local, "loop", None) is not loop:
        _local.loop = loop
        _local.files = {}
    files = _local.files
    if not files:
        loop.call_soon(files.clear)
    if key not in files:
        files[key] = _version(*key)
    return files[key]
