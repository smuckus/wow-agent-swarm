"""Archive and inspect local agent state."""

import json
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from wowswarm.client.journal import Journal

_ARCHIVE_NAME = re.compile(r".+-(\d{8}T\d{6}\.\d{6}Z)-[0-9a-f]{12}(\.zip)?")
_STATE_FILES = ("memory.sqlite3", "journal.jsonl")
_SQLITE_SIDECARS = tuple(f"memory.sqlite3-{suffix}" for suffix in ("wal", "shm", "journal"))


def _check_state(source: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f"Agent state directory not found or is a symlink: {source}")
    for name in _STATE_FILES:
        artifact = source / name
        if artifact.is_symlink() or not artifact.is_file():
            raise ValueError(f"Expected a regular state file at {artifact}")


def archive_agent(
    source: Path, archive_dir: Path, *, retire: bool = False, compress: bool = True
) -> Path:
    _check_state(source)
    archive_dir = archive_dir.resolve()
    if archive_dir.is_relative_to(source.resolve()):
        raise ValueError("The archive directory must be outside the agent state directory")

    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    destination = archive_dir / f"{source.name}-{timestamp}-{uuid4().hex[:12]}"
    if compress:
        destination = destination.with_name(f"{destination.name}.zip")
        with tempfile.TemporaryDirectory(dir=archive_dir, prefix=".archive-") as staging:
            snapshot = Path(staging) / "state.zip"
            snapshot.touch(mode=0o600)
            with ZipFile(snapshot, "w", compression=ZIP_DEFLATED) as archive:
                for path in source.rglob("*"):
                    if path.is_symlink() or not (path.is_file() or path.is_dir()):
                        raise ValueError(f"Cannot compress unsupported state entry: {path}")
                    archive.write(path, path.relative_to(source))
            snapshot.rename(destination)
        if retire:
            # Publish the completed ZIP before removing the original directory.
            try:
                with tempfile.TemporaryDirectory(dir=source.parent, prefix=".retire-") as staging:
                    source.rename(Path(staging) / "state")
            except OSError as exc:
                raise OSError(
                    f"Archive saved to {destination}, but retirement failed: {exc}"
                ) from exc
    elif retire:
        # A single rename keeps the live state intact if the move fails.
        source.rename(destination)
    else:
        with tempfile.TemporaryDirectory(dir=archive_dir, prefix=".archive-") as staging:
            snapshot = Path(staging) / "state"
            shutil.copytree(source, snapshot, symlinks=True)
            snapshot.rename(destination)
    return destination


def list_archives(root: Path) -> list[tuple[Path, int]]:
    entries = []
    try:
        paths = list(root.resolve().iterdir())
    except FileNotFoundError:
        return []
    for path in paths:
        match = _ARCHIVE_NAME.fullmatch(path.name)
        if match is None or path.is_symlink():
            continue
        if match[2]:
            if path.is_file():
                entries.append((match[1], path, path.stat().st_size))
            continue
        if not path.is_dir():
            continue
        if not all((path / name).is_file() for name in _STATE_FILES):
            continue
        size = sum(
            file.stat().st_size
            for file in path.rglob("*")
            if not file.is_symlink() and file.is_file()
        )
        entries.append((match[1], path, size))
    return [(path, size) for _, path, size in sorted(entries, reverse=True)]


def read_timeline(source: Path) -> list[dict]:
    if source.is_file() and source.suffix == ".zip":
        with (
            ZipFile(source) as archive,
            tempfile.TemporaryDirectory(prefix="agent-timeline-") as temp,
        ):
            restored = Path(temp)
            members = set(archive.namelist())
            for name in (*_STATE_FILES, *_SQLITE_SIDECARS):
                if name in members:
                    with archive.open(name) as src, (restored / name).open("wb") as dest:
                        shutil.copyfileobj(src, dest)
            return _read_state_timeline(restored)
    return _read_state_timeline(source)


def _read_state_timeline(source: Path) -> list[dict]:
    _check_state(source)
    database = (source / "memory.sqlite3").resolve().as_uri()
    with closing(sqlite3.connect(f"{database}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        episodes = []
        for row in connection.execute("SELECT * FROM episodes ORDER BY id"):
            episode = dict(row)
            created = episode.pop("created")
            episode["summary"] = json.loads(episode["summary"])
            episode["report"] = json.loads(episode["report"])
            episodes.append({"t": created, "kind": "policy_episode", "data": episode})

    events = []
    for event in Journal.load(source / "journal.jsonl"):
        events.append({"t": event.pop("t"), "kind": event.pop("kind"), "data": event})
    return sorted([*events, *episodes], key=lambda entry: entry["t"])
