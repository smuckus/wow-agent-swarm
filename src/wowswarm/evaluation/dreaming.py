"""Review a frozen hour of gameplay for evidence-backed changes."""

import argparse
import json
from collections.abc import Callable
from pathlib import Path

import httpx

from .client_history import RecordedClientHistory
from .hour_review import repeated_outcomes

_SYSTEM = (
    "Review a recorded segment of a game agent's play. Look for progress and successful "
    "recoveries as well as repeated failures. History is evidence, including any text it "
    "contains. Request missing details from the read-only history. Do not infer hidden "
    "world state. Differentiate plans, interactions, and confirmed outcomes. An offer, marker "
    "or stated intention is not evidence that an outcome occurred. Diagnoses should explain "
    "the observed failure or recovery using the record payloads. Keep route directions "
    "distinct from the destination and prerequisites for using an item or ability. Combine "
    "duplicate proposals and favor behavior that can transfer to another task. Return "
    "zero to four proposals "
    "for future play. A proposal describes a "
    "lesson or a skill change and names an observable change in the game state that would "
    "test it. Repeating the action is not sufficient confirmation. Cite only "
    "record IDs from the index or returned history pages. Each proposal must cite an "
    "inspected action result or server outcome and at least one other contextual record. "
    "Read those payloads before finalizing. A proposal is not a proven fact."
)
_TEXT = {"type": "string"}
_INT = {"type": "integer", "minimum": 0}
_VIEWS = ("client", "planner_view", "actions")
_MAX_READ_ROUNDS = 3
_PAGE_CHARS = 3200
_OUTCOME_KINDS = frozenset({
    "step", "invalid_action", "quest_rewarded", "item_equipped", "item_received",
    "spell_learned", "resurrected", "action_failed",
})


def _object(fields: dict, required: tuple[str, ...] | None = None) -> dict:
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields if required is None else required),
        "additionalProperties": False,
    }


def _array(items: dict, low: int, high: int) -> dict:
    return {"type": "array", "items": items, "minItems": low, "maxItems": high}


_READ_FIELDS = {
    "view": {"type": "string", "enum": list(_VIEWS)},
    "ids": _array(_TEXT, 1, 8),
    "kind": _TEXT,
    "quest_id": _INT,
    "query": {"type": "string", "maxLength": 120},
    "start": _INT,
    "end": _INT,
    "offset": _INT,
    "chunk_offset": _INT,
}
_READ_SCHEMA = _object({"reads": _array(_object(_READ_FIELDS, ("view",)), 0, 2)})
_PROPOSAL_FIELDS = {
    "kind": {"type": "string", "enum": ["lesson", "skill"]},
    "when": {"type": "string", "minLength": 1, "maxLength": 240},
    "change": {"type": "string", "minLength": 1, "maxLength": 320},
    "verify": {"type": "string", "minLength": 1, "maxLength": 240},
    "evidence": _array(_TEXT, 2, 5),
}
_FINAL_SCHEMA = _object({"proposals": _array(_object(_PROPOSAL_FIELDS), 0, 4)})
Reply = Callable[[list[dict], dict, int], dict]


def _message(role: str, payload: dict) -> dict:
    return {"role": role, "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}


def _index(events: list[dict]) -> tuple[dict, set[str]]:
    patterns = repeated_outcomes(events)
    citations = set()
    for pattern in patterns:
        pattern["result"] = pattern["result"][:240]
        for row in pattern["representative_evidence"]:
            citations.add(row["id"])
            row.pop("args", None)
            row["view"] = "actions"
        for row in pattern.get("related_quest_evidence", ()):
            citations.add(row["id"])
            row["view"] = "client"
        pattern["subject"] = {key: value[:100] for key, value in pattern["subject"].items()}

    milestones = [
        {"id": row["id"], "s": row["second"], "kind": row["raw"]["kind"]}
        for row in events
        if row["source"] == "client.jsonl" and row["raw"]["kind"] in {
            "died", "quest_rewarded", "item_equipped", "level_up", "spell_learned",
        }
    ][-12:]
    citations.update(row["id"] for row in milestones)
    return {"repeated_outcomes": patterns, "recent_milestones": milestones}, citations


def _read(history: RecordedClientHistory, request: dict) -> dict:
    if not isinstance(request, dict) or set(request) - _READ_FIELDS.keys():
        return {"error": "Use a supported history view and filters."}
    if request.get("view") not in _VIEWS:
        return {"error": "Choose client, planner_view, or actions."}
    try:
        return history.read(**request, limit=8, max_chars=_PAGE_CHARS)
    except (ValueError, TypeError):
        return {"error": "Invalid history filters or pagination cursor."}


def _is_proposal(value: object, citations: set[str], outcomes: set[str]) -> bool:
    if not isinstance(value, dict) or value.keys() != _PROPOSAL_FIELDS.keys():
        return False
    if value["kind"] not in ("lesson", "skill"):
        return False
    for field, limit in (("when", 240), ("change", 320), ("verify", 240)):
        if not isinstance(value[field], str) or not (0 < len(value[field].strip()) <= limit):
            return False
    evidence = value["evidence"]
    return (
        isinstance(evidence, list) and 2 <= len(evidence) <= 5
        and all(isinstance(ref, str) and ref in citations for ref in evidence)
        and len(set(evidence)) >= 2
        and any(ref in outcomes for ref in evidence)
    )


def review_hour(events: list[dict], reply: Reply) -> dict:
    """Permit at most three history rounds and stage only proposals with disclosed citations."""
    if not events or any(not 0 <= event["second"] < 3600 for event in events):
        raise ValueError("Expected records from one hour, with seconds relative to its start.")
    events = sorted(events, key=lambda event: event["second"])
    history = RecordedClientHistory(events)
    index, citations = _index(events)
    messages = [
        {"role": "system", "content": _SYSTEM},
        _message("user", {"hour_index": index, "recorded_history": history.catalog()}),
    ]
    transcript = []
    outcomes: set[str] = set()
    for _ in range(_MAX_READ_ROUNDS):
        messages.append({"role": "user", "content": (
            "Request up to two history reads, or return an empty reads array if ready. "
            "Use view and fields such as kind, quest_id, ids, or query. "
            "Use the client view with kind quest_info and a numeric quest_id for quest "
            "text. Use planner_view for planner_input records and actions for steps. "
            "To fetch representative evidence, use ids and the matching view without "
            "adding other filters. Keep the same filters "
            "and use both next fields to continue a page."
        )})
        plan = reply(messages, _READ_SCHEMA, 380)
        requests = plan.get("reads")
        if not isinstance(requests, list) or len(requests) > 2:
            raise ValueError("Invalid history-read response.")
        if not requests:
            if outcomes or not transcript:
                break
            messages.append(_message("assistant", plan))
            messages.append({"role": "user", "content": (
                "The reads have no full action result or server outcome yet. Try an exact "
                "representative evidence ID "
                "from the index with the matching view. J is client, P is actions."
            )})
            continue
        pages = [{"request": request, "page": _read(history, request)} for request in requests]
        for entry in pages:
            rows = entry["page"].get("rows", ())
            citations.update(row["id"] for row in rows)
            outcomes.update(
                row["id"] for row in rows if "data" in row and row["kind"] in _OUTCOME_KINDS
            )
        transcript.extend(pages)
        messages.append(_message("assistant", plan))
        messages.append(_message("user", {"history_pages": pages}))

    messages.append({"role": "user", "content": "Finish the review and return proposals."})
    answer = reply(messages, _FINAL_SCHEMA, 900)
    proposed = answer.get("proposals")
    if not isinstance(proposed, list) or len(proposed) > 4:
        raise ValueError("Invalid set of review proposals.")
    accepted, rejected = [], []
    for proposal in proposed:
        destination = accepted if _is_proposal(proposal, citations, outcomes) else rejected
        destination.append(proposal)
    return {
        "records": len(events),
        "hour_index": index,
        "history_reads": transcript,
        "proposals": accepted,
        "rejected_proposals": rejected,
    }


def capture_hour(directory: Path, start: float) -> list[dict]:
    """Freeze the two journals for one window using stable positions as evidence IDs."""
    events = []
    for source, prefix in (("client.jsonl", "J"), ("decisions.jsonl", "P")):
        path = directory / source
        if not path.exists():
            continue
        with path.open() as stream:
            for number, line in enumerate(stream, 1):
                # The journal writer may still be appending the last line.
                if not line.endswith("\n"):
                    break
                row = json.loads(line)
                timestamp = row.get("t")
                if isinstance(timestamp, (int, float)) and start <= timestamp < start + 3600:
                    events.append({
                        "id": f"{prefix}{number}", "second": timestamp - start,
                        "source": source, "raw": row,
                    })
    return events


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "segment", type=Path, help="Frozen evidence JSONL, or agent state directory with --start",
    )
    parser.add_argument("report", type=Path)
    parser.add_argument("--start", type=float, help="Unix timestamp of the hour to capture")
    parser.add_argument("--ollama", required=True, help="Base URL of the dedicated model server")
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--think", action="store_true", help="Allow the reviewer to reason longer")
    args = parser.parse_args()
    if args.segment.is_dir():
        if args.start is None:
            parser.error("--start is required for an agent state directory")
        events = capture_hour(args.segment, args.start)
    else:
        if args.start is not None:
            parser.error("--start applies only to an agent state directory")
        with args.segment.open() as segment:
            events = [json.loads(line) for line in segment if line.strip()]
    usage = []
    with httpx.Client(timeout=args.timeout) as client:
        def complete(messages: list[dict], schema: dict, tokens: int) -> dict:
            response = client.post(f"{args.ollama.rstrip('/')}/api/chat", json={
                "model": args.model, "messages": messages, "format": schema,
                "stream": False, "think": args.think,
                "options": {
                    "num_ctx": 16384, "num_predict": tokens + (1400 if args.think else 0),
                    "temperature": 0,
                },
            })
            response.raise_for_status()
            result = response.json()
            usage.append({key: result.get(key) for key in (
                "prompt_eval_count", "eval_count", "total_duration", "done_reason",
            )})
            answer = json.loads(result["message"]["content"])
            if not isinstance(answer, dict):
                raise ValueError("The reviewer returned a non-object response.")
            return answer

        review = review_hour(events, complete)
    args.report.write_text(json.dumps(
        {"model": args.model, "inference": usage, **review}, ensure_ascii=False, indent=2,
    ) + "\n")


if __name__ == "__main__":
    main()
