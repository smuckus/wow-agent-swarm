"""Read-only pages of available observations from a frozen gameplay journal."""

import json
from collections import Counter
from collections.abc import Iterable

from wowswarm.client.events import player_visible

_ACTION_KINDS = {"planner", "step", "invalid_action", "state_inspection", "goal_satisfied"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class RecordedClientHistory:
    """Keep complete recorded fields, with separate sources for observations and decisions."""

    def __init__(self, events: Iterable[dict]):
        self._views: dict[str, list[dict]] = {
            "client": [],
            "planner_view": [],
            "actions": [],
        }
        for event in events:
            raw = event["raw"]
            kind = raw["kind"]
            if event["source"] == "client.jsonl" and player_visible(raw):
                view, data = "client", raw
            elif event["source"] == "decisions.jsonl" and kind == "planner_input":
                try:
                    body = json.loads(raw["messages"][-1]["content"])
                except (IndexError, KeyError, TypeError, ValueError):
                    continue
                if not isinstance(body, dict):
                    continue
                view, data = (
                    "planner_view",
                    {
                        key: body[key]
                        for key in (
                            "observations",
                            "task_observations",
                            "inspection_result",
                            "inspection_history",
                            "inspection_results",
                            "inspection_dialogue",
                        )
                        if key in body
                    },
                )
            elif event["source"] == "decisions.jsonl" and kind in _ACTION_KINDS:
                view, data = "actions", raw
            else:
                continue
            self._views[view].append(
                {
                    "id": event["id"],
                    "second": event["second"],
                    "kind": kind,
                    "data": data,
                }
            )

    def catalog(self) -> dict:
        kinds = Counter(row["kind"] for row in self._views["client"])
        return {
            "client_event_kinds": dict(sorted(kinds.items())),
            "planner_view_count": len(self._views["planner_view"]),
            "client_snapshot_count": kinds.get("snapshot", 0),
            "coverage": (
                "Client events contain their complete recorded payloads. Planner views contain "
                "the recorded observation, task-state and inspection fields. These sources do "
                "not reconstruct observations that were never saved."
            ),
        }

    def read(
        self,
        *,
        view: str = "client",
        kind: str = "",
        quest_id: int | None = None,
        query: str = "",
        ids: Iterable[str] = (),
        start: float = 0,
        end: float | None = None,
        offset: int = 0,
        chunk_offset: int = 0,
        limit: int = 8,
        max_chars: int = 3800,
    ) -> dict:
        """Page complete records, or reversible JSON chunks if a record exceeds the page."""
        if view not in self._views:
            raise ValueError(f"unknown history view {view!r}")
        if min(offset, chunk_offset) < 0 or limit < 1 or max_chars < 512:
            raise ValueError("invalid page limits or time range")
        if end is not None and end < start:
            raise ValueError("history end precedes start")
        ids = set(ids)
        query = query.casefold().strip()
        matches = [
            row
            for row in self._views[view]
            if start <= row["second"]
            and (end is None or row["second"] < end)
            and (not kind or row["kind"] == kind)
            and (quest_id is None or str(row["data"].get("quest_id")) == str(quest_id))
            and (not ids or row["id"] in ids)
            and (not query or query in _json(row["data"]).casefold())
        ]
        result: dict = {"matches": len(matches), "rows": [], "next": None}
        if offset >= len(matches):
            result["coverage"] = "No further matching records in this recorded view."
            return result

        for row in matches[offset : offset + limit]:
            if chunk_offset or len(_json([*result["rows"], row])) > max_chars:
                if result["rows"]:
                    break
                result["rows"].append(self._chunk(row, chunk_offset, max_chars))
                chunk_offset = result["rows"][0]["next_char"]
                if chunk_offset is None:
                    offset += 1
                break
            result["rows"].append(row)
            offset += 1
        if offset < len(matches):
            result["next"] = {"offset": offset, "chunk_offset": chunk_offset or 0}
        return result

    @staticmethod
    def _chunk(row: dict, offset: int, max_chars: int) -> dict:
        serialized = _json(row["data"])
        if offset >= len(serialized):
            raise ValueError("chunk offset is past the recorded payload")
        page = {
            "id": row["id"],
            "second": row["second"],
            "kind": row["kind"],
            "char_offset": offset,
            "total_chars": len(serialized),
        }
        low, high = offset + 1, min(offset + max_chars, len(serialized))
        while low < high:
            end = (low + high + 1) // 2
            candidate = page | {"json_chunk": serialized[offset:end], "next_char": end}
            if len(_json([candidate])) <= max_chars:
                low = end
            else:
                high = end - 1
        return page | {
            "json_chunk": serialized[offset:low],
            "next_char": low if low < len(serialized) else None,
        }
