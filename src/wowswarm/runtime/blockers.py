"""Fold an agent's local diagnostics into questions and one current stall brief."""

import json
from collections import Counter
from pathlib import Path


def _normalized(value):
    return " ".join(str(value).casefold().split())


def questions(progress):
    """Match observed objective entries, including old journals with only names."""
    quests = {q["id"]: q for q in progress["quests"]}
    for flag in progress["blockers"]:
        reason = flag["reason"]
        if reason in {
            "action_cycle",
            "action_failed",
            "no_xp_or_quest_progress",
            "repeated_deaths",
            "no_viable_plan",
        }:
            continue  # evidence about the episode, not independent questions
        qid = flag.get("quest")
        quest = quests.get(qid, {})
        subject = flag.get("item") or flag.get("target") or flag.get("service")
        entry = flag.get("entry")
        kind = {
            "unverified_item_source": "item",
            "interaction_required": "interact",
            "missing_target": "kill",
        }.get(reason)
        if kind:
            matches = [
                r
                for r in quest.get("remaining", [])
                if r["kind"] == kind
                and (
                    r["entry"] == (entry or subject)
                    or (not entry and r["name"] and _normalized(r["name"]) == _normalized(subject))
                )
            ]
            if len(matches) == 1:
                entry = matches[0]["entry"]
                subject = matches[0]["name"] or subject
        key = (reason, qid, entry or _normalized(subject))
        yield (
            key,
            dict(
                reason=reason, quest_id=qid, quest=quest.get("title"), subject=subject, entry=entry
            ),
        )


def progress_key(row):
    # Names, elapsed time, facing, position and objective order are immaterial.
    return json.dumps(
        [
            row["level"] if "focus_quest" not in row else None,
            row["xp"] if "focus_quest" not in row else None,
            sorted(
                (
                    q["id"],
                    q.get("complete"),
                    sorted((r["kind"], r["entry"], r["left"]) for r in q["remaining"]),
                )
                for q in row["quests"]
            ),
        ]
    )


class BlockerLedger:
    """Single writer per character. Persist the active window, never an LLM backlog."""

    def __init__(self, owner, goal, path: Path | None = None):
        self.path = path
        self.owner = str(owner)
        self.goal = goal
        self.state = {}
        if path and path.exists():
            saved = json.loads(path.read_text())
            if saved["owner"] == self.owner and saved["goal"] == goal:
                self.state = saved["state"]

    def _save(self):
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(owner=self.owner, goal=self.goal, state=self.state)))
            tmp.replace(self.path)

    def step(self, row):
        if not self.state:
            return
        args = row.get("args") or {}
        action = row["action"]
        attempts = self.state["attempts"]
        attempts[action] = attempts.get(action, 0) + 1
        evidence = self.state["recent"]
        outcome = dict(
            action=action[:48],
            target=str(args.get("target") or args.get("heading") or "")[:64],
            quest=args.get("quest"),
            status=row["status"],
            result=str(row["result"])[:120],
        )
        if "observed_attackers" in row:
            outcome["observed_attackers"] = row["observed_attackers"][:5]
        if outcome in evidence:
            evidence.remove(outcome)
        evidence.append(outcome)
        del evidence[:-3]

    def observe(self, row):
        """Return a single notification on entry into a sustained stall."""
        key = progress_key(row)
        if self.state.get("progress") != key:
            self.state = dict(
                progress=key,
                since=row["t"],
                recent=[],
                attempts={},
                flags={},
                episode=None,
                acknowledged=False,
            )
        s = self.state
        # Only current prerequisites are eligible. Historical attempts and failures
        # describe the whole window and are not attributed to each open quest.
        current = {}
        totals = s.setdefault("counts", {})
        for identity, question in questions(row):
            signature = json.dumps(identity)
            if signature not in current:
                totals[signature] = totals.get(signature, 0) + 1
                current[signature] = dict(question, reports=totals[signature])
        s["flags"] = current
        reasons = {b["reason"] for b in row["blockers"]}
        s["signals"] = sorted(reasons - {q["reason"] for q in current.values()})
        s["seconds"] = row["seconds_without_progress"]
        s["stalled"] = "no_xp_or_quest_progress" in reasons
        opened = s["stalled"] and s["episode"] is None
        if opened:
            s["episode"] = f"{self.owner}/{row['t']}"
        self._save()
        return self.pending() if opened else None

    def _issues(self):
        recent = self.state["recent"]

        def rank(q):
            direct = any(
                (q["quest_id"] and a["quest"] == q["quest_id"])
                or (a["target"] and _normalized(a["target"]) == _normalized(q["subject"]))
                for a in recent
            )
            return direct, q["reports"]

        return sorted(self.state["flags"].values(), key=rank, reverse=True)

    def primary(self):
        """Keep the exact objective identity separate from its abbreviated display text."""
        if self.state.get("flags"):
            row = self._issues()[0]
            return row["reason"], row["quest_id"], row["entry"] or _normalized(row["subject"])

    def peer_brief(self):
        """A durable stall may have signals alone, with no named objective."""
        if not self.state.get("stalled"):
            return None
        issues = self._issues()
        brief = self._brief(issues)
        # Objective questions already have their own loot and direction channels.
        # Surface cross-cutting obstacles even when several quests are open.
        issue = next((q for q in issues if not q["quest_id"] and q["reports"] >= 2), None)
        if not issue and issues and not set(brief["signals"]) - {"no_xp_or_quest_progress"}:
            issue = issues[0]
        if issue:
            brief["issue"] = issue
            brief["identity"] = next(k for k, v in self.state["flags"].items() if v is issue)
        return brief

    def pending(self):
        """Read the latest evidence, including any updates since notification."""
        s = self.state
        if not s.get("stalled") or s["acknowledged"]:
            return None
        return self._brief(self._issues())

    def follow_up(self, question, episode, since):
        """Refresh an existing question even when unrelated progress reset the stall."""
        subject = self.state.get("flags", {}).get(json.dumps(question))
        if not subject:
            return None
        issues = [subject, *(q for q in self._issues() if q is not subject)]
        return dict(self._brief(issues), episode=episode, since=since)

    def _brief(self, issues):
        s = self.state
        return dict(
            episode=s["episode"],
            goal=self.goal[:240],
            seconds=s["seconds"],
            since=s["since"],
            signals=s["signals"],
            attempts=dict(Counter(s["attempts"]).most_common(5)),
            recent=list(s["recent"]),
            questions=[
                dict(
                    reason=q["reason"],
                    quest=(q["quest"] or "")[:80],
                    subject=str(q["subject"] or "")[:80],
                    reports=q["reports"],
                )
                for q in issues[:3]
            ],
            other_questions=max(0, len(issues) - 3),
            **({"previous_experiment": s["experiment"]} if "experiment" in s else {}),
        )

    def reconsider(self):
        """After the external cooldown, retry only if the agent continued playing."""
        s = self.state
        if (
            s.get("stalled")
            and s["acknowledged"]
            and "experiment" in s
            and sum(s["attempts"].values()) > s["experiment"]["steps_at_reply"]
        ):
            s["acknowledged"] = False
            self._save()

    def record_trial(self, episode, skill, args, status, verified):
        if self.state.get("episode") == episode and "experiment" in self.state:
            self.state["experiment"]["last_trial"] = dict(
                skill=skill, args=args, status=status, verified=verified
            )
            self._save()

    def acknowledge(self, episode, *, actions=None):
        """A late response cannot consume a newer episode."""
        if not episode or self.state.get("episode") != episode:
            return False
        if actions is not None:
            self.state["experiment"] = dict(
                proposed=actions,
                steps_at_reply=sum(self.state["attempts"].values()),
                last_trial=None,
            )
        self.state["acknowledged"] = True
        self._save()
        return True


def ground_brief(brief, snapshot, skills):
    """Enrich only on demand, from the character's current observations and skill contracts."""
    if not brief:
        return None
    recent = brief["recent"]
    priority = {q["quest"]: i for i, q in enumerate(reversed(brief["questions"]), 1) if q["quest"]}
    quests = []
    for qid in snapshot["quest_log"]:
        info = snapshot["quests"].get(qid, {})
        title = info.get("title") or ""
        objective = info.get("objective_text") or ""
        details = info.get("details") or ""
        relevant = any(
            a["quest"] == qid
            or (len(a["target"]) > 2 and _normalized(a["target"]) in _normalized(objective))
            for a in recent
        )
        quests.append(
            (
                # Preserve the question being translated even if recent steps
                # mention three other quests.
                (priority.get(title, 0), relevant),
                dict(
                    title=title[:80],
                    quest_log_complete=snapshot["quest_log"][qid].get(
                        "quest_log_complete", snapshot["quest_log"][qid].get("complete")
                    ),
                    objective=objective[:2048],
                    details=details[:4096],
                    truncated=len(objective) > 2048 or len(details) > 4096,
                    remaining_counters=info.get("remaining_counters"),
                ),
            )
        )
    quests.sort(key=lambda pair: pair[0], reverse=True)
    controls = {}
    for name in dict.fromkeys([*brief["attempts"], *skills]):
        if name not in skills:
            continue
        spec = skills[name]
        args = [
            key if value.get("required") else key + "?"
            for key, value in spec.get("input_schema", {}).items()
        ]
        controls[name] = dict(args=args[:6], use=spec.get("description", "")[:130])
        if len(controls) >= 12:
            break
    return dict(
        brief,
        quest_context=[q for _, q in quests[:3]],
        other_quests=max(0, len(quests) - 3),
        skill_reference=controls,
    )
