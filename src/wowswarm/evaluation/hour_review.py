"""Summarize repeated outcomes from a frozen, time-ordered gameplay journal."""

from collections import defaultdict
from collections.abc import Iterable


def repeated_outcomes(events: Iterable[dict]) -> list[dict]:
    """Link repeated actions to representative attempts and related quest evidence."""
    groups = defaultdict(list)
    quest_evidence = defaultdict(list)
    for event in events:
        row = event["raw"]
        kind = row["kind"]
        if kind == "step":
            args = row.get("args") or {}
            # Keep retries together when callers vary incidental inputs such as equip slot.
            subject = tuple(
                (key, str(args[key]))
                for key in ("target", "item", "quest", "recipe")
                if key in args
            )
            key = (row["action"], row["status"], str(row.get("result") or ""), subject)
            groups[key].append(event)
        elif kind == "invalid_action":
            key = ("planner", "rejected", str(row.get("reason") or ""), ())
            groups[key].append(event)
        elif kind in {"quest_info", "quest_rewarded"} and row.get("quest_id") is not None:
            quest_evidence[str(row["quest_id"])].append(
                {
                    "id": event["id"],
                    "s": event["second"],
                    "kind": kind,
                    "quest_id": row["quest_id"],
                    "title": row.get("title"),
                }
            )

    ranked = sorted(
        ((key, members) for key, members in groups.items() if len(members) >= 2),
        key=lambda item: (-len(item[1]), item[1][0]["second"], item[0]),
    )
    failure_status = {"needs_replan", "rejected", "failed", "interrupted"}
    failures = [item for item in ranked if item[0][1] in failure_status][:7]
    other = [item for item in ranked if item[0][1] not in failure_status][:4]

    summary = []
    for (action, status, result, subject), members in (*failures, *other):
        subjects = dict(subject)
        links = quest_evidence.get(subjects.get("quest"), ())
        samples = sorted({0, len(members) // 2, len(members) - 1})
        summary.append(
            {
                "action": action,
                "status": status,
                "result": result,
                "subject": subjects,
                **({"related_quest_evidence": links[:3]} if links else {}),
                "count": len(members),
                "seconds": [members[0]["second"], members[-1]["second"]],
                "representative_evidence": [
                    {"id": event["id"], "s": event["second"], "args": event["raw"].get("args", {})}
                    for event in (members[index] for index in samples)
                ],
            }
        )
    return summary
