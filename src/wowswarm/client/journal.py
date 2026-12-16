"""The event journal: everything the client observed, in order (REQUIREMENTS.md R25).

Each event is a dict with a wall-clock time `t`, a `kind`, and event data. It
holds only what the client received from the server or did itself (R4). Events
are kept in memory and, with a path, appended to a JSON Lines file, which
survives restarts and can be queried later.
"""

from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any


class Journal:
    def __init__(self, path: str | Path | None = None, keep: int = 10_000) -> None:
        self.path = Path(path) if path else None
        self.events: deque[dict[str, Any]] = deque(maxlen=keep)
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._file = None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self.path.open("a", encoding="utf-8")

    def record(self, kind: str, **data: Any) -> dict[str, Any]:
        event = {"t": round(time.time(), 3), "kind": kind, **data}
        self.events.append(event)
        if self._file:
            self._file.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            self._file.flush()
        for listener in list(self._listeners):
            listener(event)
        return event

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def query(
        self,
        kinds: Iterable[str] | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> list[dict[str, Any]]:
        wanted = set(kinds) if kinds else None
        return [
            e
            for e in self.events
            if (wanted is None or e["kind"] in wanted)
            and (since is None or e["t"] >= since)
            and (until is None or e["t"] <= until)
        ]

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None

    def reopen(self) -> None:
        """Continue appending after a client returns from a closed connection."""
        if self.path and self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self.path.open("a", encoding="utf-8")

    @staticmethod
    def load(path: str | Path) -> list[dict[str, Any]]:
        with Path(path).open(encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
