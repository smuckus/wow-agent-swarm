"""Bounded, agent-local activity snapshots for R13 inspection."""

from __future__ import annotations

import json
import time

MAX_GOAL = 500
MAX_TEXT = 500
MAX_MESSAGES = 12
MAX_LOGS = 8
MAX_FAILURES = 8
MAX_POLICY_PREVIEW = 6000


def _text(value, limit: int = MAX_TEXT) -> str:
    if isinstance(value, str):
        return value[:limit]
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))[:limit]


def summarize_policy_report(report: dict | None) -> dict | None:
    if not isinstance(report, dict):
        return None
    failed = []
    for action in list(report.get("failed_actions") or [])[-MAX_FAILURES:]:
        if isinstance(action, dict):
            failed.append(
                {
                    "action": _text(action.get("action"), 64),
                    "reason": _text(action.get("reason"), 200),
                }
            )
    return {
        "reason": _text(report.get("reason"), 64),
        "detail": _text(report.get("detail"), 500),
        "duration": round(float(report.get("duration") or 0), 3),
        "result": _text(report.get("result"), 1000),
        "logs": [_text(line, MAX_TEXT) for line in list(report.get("logs") or [])[-MAX_LOGS:]],
        "failed_actions": failed,
    }


def _recent_messages(client) -> list[dict]:
    messages = []
    events = client.journal.query(["chat", "said", "mail_sent", "mail_read", "mail_arrived"])
    for event in reversed(events):
        if len(messages) >= MAX_MESSAGES:
            break
        kind = event["kind"]
        if kind == "chat":
            if event.get("chat_type") != "say":
                continue
            messages.append(
                {
                    "kind": "say",
                    "from": _text(event.get("sender"), 128),
                    "to": "",
                    "subject": "",
                    "text": _text(event.get("message"), 300),
                }
            )
        elif kind == "said":
            messages.append(
                {
                    "kind": "say",
                    "from": "self",
                    "to": "",
                    "subject": "",
                    "text": _text(event.get("message"), 300),
                }
            )
        elif kind == "mail_sent":
            messages.append(
                {
                    "kind": "mail",
                    "from": "",
                    "to": _text(event.get("recipient"), 128),
                    "subject": _text(event.get("subject"), 200),
                    "text": _text(event.get("body"), 300),
                }
            )
        elif kind == "mail_read":
            letter = client.mails.get(event.get("mail_id"), {})
            messages.append(
                {
                    "kind": "mail",
                    "from": _text(letter.get("sender_name"), 128),
                    "to": "",
                    "subject": _text(event.get("subject"), 200),
                    "text": _text(event.get("body"), 300),
                }
            )
        else:
            messages.append(
                {"kind": "mail", "from": "", "to": "", "subject": "", "text": "New mail arrived"}
            )
    return list(reversed(messages))


def build_activity(
    client,
    *,
    goal: str,
    turn: int,
    strategy: dict,
    phase: str,
    last_report: dict | None,
    decision=None,
    policy_source: str | None = None,
) -> dict:
    """Return the fixed dashboard schema for one agent's current activity."""
    plan = strategy.get("plan") if isinstance(strategy, dict) else []
    if not isinstance(plan, list):
        plan = []
    decision_summary = None
    if decision is not None:
        decision_summary = {
            "action": _text(decision.action, 32),
            "intent": _text(decision.intent, MAX_TEXT),
            "summary": _text(decision.summary, MAX_TEXT),
            "skill": _text(decision.skill_name, 64),
        }
    activity = {
        "goal": _text(goal, MAX_GOAL),
        "turn": max(0, int(turn)),
        "phase": phase,
        "updated_at": round(time.time(), 3),
        "strategy": {
            "intent": _text(strategy.get("intent") if isinstance(strategy, dict) else ""),
            "plan": [_text(step) for step in list(plan or [])[:10]],
            "expectation": _text(strategy.get("expectation") if isinstance(strategy, dict) else ""),
        },
        "decision": decision_summary,
        "last_report": summarize_policy_report(last_report),
        "messages": _recent_messages(client),
    }
    if policy_source:
        activity["policy_preview"] = {
            "source": policy_source[:MAX_POLICY_PREVIEW],
            "truncated": len(policy_source) > MAX_POLICY_PREVIEW,
        }
    return activity
