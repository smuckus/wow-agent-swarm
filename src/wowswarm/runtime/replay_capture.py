"""Collect bounded evidence from one source-backed live skill attempt."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from typing import Any

from wowswarm.client.events import ObservationEvent

from .replay_protocol import MAX_REPLAY_BYTES, pack


@dataclass(slots=True)
class ReplayCapture:
    entries: list[list] = field(default_factory=list)
    size: int = 0
    unavailable: str | None = None

    def add(self, operation: str, *values: Any) -> None:
        if self.unavailable is not None:
            return
        try:
            entry = [operation, *(pack(value) for value in values)]
            self.size += len(json.dumps(entry, allow_nan=False))
            if self.size > MAX_REPLAY_BYTES:
                raise ValueError("recorded skill evidence exceeded the replay limit")
        except (TypeError, ValueError, RecursionError) as exc:
            self.unavailable = str(exc)
            self.entries.clear()
        else:
            self.entries.append(entry)

    def start(self, inputs: dict, cause: ObservationEvent | None, snapshot: dict) -> None:
        data = {key.name: getattr(cause, key.name) for key in fields(cause)} if cause else None
        self.add("start", inputs, data, snapshot)

    def finish(self, expected: dict) -> str | None:
        self.add("finish", expected)
        return json.dumps(self.entries, allow_nan=False) if self.unavailable is None else None
