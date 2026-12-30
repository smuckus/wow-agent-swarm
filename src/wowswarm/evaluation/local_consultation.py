"""Asynchronous blocker investigations and durable, locally grounded subgoals."""

import asyncio
import json
import random
import time
from collections import deque
from contextlib import asynccontextmanager, suppress

import httpx

from wowswarm.dashboard import shared_model
from wowswarm.inference import broker_client
from wowswarm.inference.ollama import FLEET_CONTEXT
from wowswarm.runtime.blockers import progress_key, questions
from wowswarm.runtime.services import search_satisfied

from . import consultation, subgoals
from .local_navigation import adviser_specs, traversal_guide
from .quest_skills import QuestSkills

ADVICE_DELAY = (720, 1080)
RETRY_DELAY = (120, 300)
INFERENCE_SECONDS = 180
MAX_AGE = 900
SOCIAL_GRACE = 180


class Superseded(Exception):
    """The question changed before inference finished."""


class LocalConsultant:
    def __init__(self, player, adventure, ledger, specs, audit, path, admission, model, dashboard):
        self.player, self.adventure, self.ledger = player, adventure, ledger
        self.specs, self.audit, self.path = adviser_specs(specs), audit, path
        self.admission, self.model, self.dashboard = admission, model, dashboard
        self.history = deque(maxlen=256)
        self.job = self.plan = self.chosen = self.scope = None
        self.next_allowed = 0
        self.retry_episode = None
        self.failures = 0
        self.admitted = False
        self.followups = 0
        self.review = None
        if path.exists():
            saved = json.loads(path.read_text())
            if saved["owner"] == ledger.owner:
                self.next_allowed = saved["next_allowed"]
                self.retry_episode = saved.get("retry_episode")
                self.failures = saved.get("failures", 0)
                if saved.get("goal") == ledger.goal and saved.get("scope"):
                    self.scope, self.plan = saved["scope"], saved["plan"]
                    self.review, self.followups = saved["review"], saved["followups"]
                    self.scope.setdefault("since", self.scope["until"] - MAX_AGE)
                    if self.scope["question"]:
                        self.scope["question"] = tuple(self.scope["question"])
                    # A saved legacy loop may have already attempted its last leg.
                    if self.plan and self.plan.pop("pending_result", False):
                        self._finish("outcome unknown after restart")
                    elif (
                        self.plan
                        and not subgoals.objective(self.plan)
                        and self.plan["attempts"] > self.plan["cursor"]
                    ):
                        self._finish("already attempted")

                if "failures" not in saved and self.next_allowed > time.time():
                    # One-time migration of the old hour-long, admission-based window.
                    window = ADVICE_DELAY if self.plan else RETRY_DELAY
                    self.next_allowed = min(
                        self.next_allowed, time.time() + random.uniform(*window)
                    )
                    self._save()

    def _defer(self, episode, outcome):
        if outcome == "plan":
            self.retry_episode = None
            self.failures = 0
            delay = random.uniform(*ADVICE_DELAY)
        else:
            self.failures = self.failures + 1 if self.retry_episode == episode else 1
            self.retry_episode = episode
            delay = random.uniform(*RETRY_DELAY) * 2 ** min(2, self.failures - 1)
        self.next_allowed = time.time() + delay
        self._save()
        self.audit(
            "consultation_cooldown",
            episode=episode,
            outcome=outcome,
            failures=self.failures,
            seconds=round(delay, 1),
            until=self.next_allowed,
        )

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                dict(
                    owner=self.ledger.owner,
                    goal=self.ledger.goal,
                    next_allowed=self.next_allowed,
                    retry_episode=self.retry_episode,
                    failures=self.failures,
                    scope=self.scope if self.plan or self.review else None,
                    plan=self.plan,
                    review=self.review,
                    followups=self.followups,
                )
            )
        )
        tmp.replace(self.path)

    def summary(self):
        p = self.plan or self.review
        if not p:
            return None
        return dict(
            evidence="observe" if subgoals.objective(p) else "verify_steps",
            subject=p["subject"],
            attempts=p["attempts"],
            limit=0 if subgoals.objective(p) else len(p["actions"]),
            yards=p["yards"],
            followups=self.followups,
            maximum=subgoals.MAX_FOLLOWUPS,
            status="active" if self.plan else "follow-up",
            reason=p.get("reason", ""),
            method=p["actions"][p["cursor"]]["skill"],
        )

    def _finish(self, reason):
        p, self.plan = self.plan, None
        self.review = None
        # A verified step and a resolved blocker are different observations.
        # Only a still-open question can receive a new proposal on the next decision.
        if self.scope["question"] and self.followups < subgoals.MAX_FOLLOWUPS:
            self.review = dict(p, reason=reason)
        self.audit(
            "subgoal_finished",
            episode=self.scope["episode"],
            reason=reason,
            experiment=p,
            follow_up=bool(self.review),
        )
        self._save()

    @asynccontextmanager
    async def watch(self):
        try:
            yield
        finally:
            if self.job:
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)

    def _current(self, state):
        scope = self.scope
        if not scope or scope["until"] <= time.time():
            return False
        if state["character"]["map_id"] != scope["map_id"]:
            return False
        # An active, specific objective survives incidental exploration XP.
        # Initial requests still belong to the exact frozen ledger window.
        active_quest = (self.plan or self.review) and scope["quest"] in state["quest_log"]
        if not active_quest and progress_key(self.adventure.context) != scope["progress"]:
            return False
        progress = dict(self.adventure.context, blockers=self.adventure.blockers)
        return not scope["question"] or scope["question"] in dict(questions(progress))

    def _waiting(self, quest, now):
        advice = self.adventure.advice
        if not advice:
            return False
        for row in (*advice.pending.values(), *advice.queue, *advice.plans.values()):
            scope = row.get("help")
            started = row.get("sent") or row.get("queued") or row.get("created", 0)
            if (
                isinstance(scope, dict)
                and scope["episode"] == self.ledger.state.get("episode")
                and now - started < SOCIAL_GRACE
            ):
                return True
        if not quest:
            return False
        # Give peer evidence a chance, but don't wait for an entire mailbox TTL.
        return (
            any(
                t["quest"] == quest and now - t["sent"] < SOCIAL_GRACE
                for t in advice.pending.values()
            )
            or any(
                t.get("quest") == quest and now - t["queued"] < SOCIAL_GRACE for t in advice.queue
            )
            or any(
                t["quest"] == quest and now - t.get("created", 0) < SOCIAL_GRACE
                for t in advice.plans.values()
            )
        )

    def observe(self, state, progress, *, dialog_actions=()):
        if self.scope and not self._current(state):
            self.audit(
                "consultation_retired",
                episode=self.scope["episode"],
                progress_changed=progress_key(progress) != self.scope["progress"],
            )
            self.scope = self.plan = self.review = None
            self._save()
            if self.job and not self.job.done():
                self.job.cancel()
        now = time.time()
        if self.plan and self.plan["skipped"] >= 4 and not self.chosen:
            self._finish("method unavailable")
        if self.plan or (self.job and not self.job.done()):
            return
        if not self.review and now < self.next_allowed:
            return
        if self.review and self.scope["question"]:
            question = self.scope["question"]
            brief = self.ledger.follow_up(question, self.scope["episode"], self.scope["since"])
        else:
            self.ledger.reconsider()
            brief = self.ledger.pending()
            question = self.ledger.primary()
        if not brief:
            return
        if self.review:
            if (
                self.followups >= subgoals.MAX_FOLLOWUPS
                or self.scope["episode"] != brief["episode"]
                or self.scope["question"] != question
            ):
                self.review = None
                self._save()
                return
            brief["last_subgoal"] = self.review
        brief["open_dialog_actions"] = list(dialog_actions)[:16]
        brief["traversal"] = traversal_guide(self.specs)
        issue = next(iter(brief["questions"]), None)
        quest = question[1] if question else None
        if self._waiting(quest, now):
            return
        if self.review:
            self.followups += 1
            self._save()
        else:
            self.followups = 0
        self.scope = dict(
            episode=brief["episode"],
            since=brief["since"],
            map_id=state["character"]["map_id"],
            progress=progress_key(progress),
            question=question,
            quest=quest,
            until=self.scope["until"] if self.review else now + MAX_AGE,
        )
        self.audit(
            "consultation_queued",
            episode=brief["episode"],
            question=issue,
            model=self.model,
            followup=self.followups,
        )
        self.job = asyncio.create_task(
            self._run(state, brief, progress), name="blocker-consultation"
        )

    async def _run(self, state, brief, progress):
        episode = brief["episode"]
        self.admitted = False
        try:
            async with asyncio.timeout(self.scope["until"] - time.time()):
                events = self.player.events(
                    consultation.EVENTS | {"identified", "appeared"}, since=brief["since"]
                )
                for q in progress["quests"]:
                    info = state["quests"].get(q["id"], {})
                    events.append(
                        dict(
                            kind="quest_info",
                            t=progress["t"],
                            quest_id=q["id"],
                            objective_text=info.get("objective_text"),
                            details=info.get("details"),
                        )
                    )
                case = await asyncio.to_thread(
                    consultation.Evidence.live,
                    state["character"],
                    brief,
                    progress,
                    self.specs,
                    events,
                    list(self.history),
                )
                case.brief["road_headings_in_reach"] = QuestSkills._road_headings(state)
                case.brief["position"] = state["character"].get("position")
                # Capacity is observed even when no vendor visit was evaluated.
                capacity = state.get("storage_capacity") or {}
                case.brief["free_slots"] = capacity.get("free_slots", case.brief["free_slots"])
                case.brief["empty_bag_slots"] = capacity.get("empty_bag_slots")
                case.brief["inventory"] = [
                    {k: i[k] for k in ("name", "count", "category") if k in i}
                    for i in state.get("inventory", ())
                    if i.get("name")
                ]
                case.brief["location"] = state["character"].get("location")
                case.brief["usable_items"] = [
                    dict(item=i["name"], description=i["activation"].get("description"))
                    for i in state.get("inventory", ())
                    if i.get("activation") and i.get("name")
                ]
                report, plan = await self._investigate(case)
                steps = plan["actions"] if plan else []
                target_step = steps[-1] if steps and steps[-1].get("objective") else None
                if target_step and self.scope and self.scope["quest"]:
                    target_step["args"].setdefault("quest", self.scope["quest"])
                if not self.scope:
                    raise Superseded
                if self.ledger.state.get("episode") != episode and not self.review:
                    raise Superseded
                self.audit(
                    "consultation_advice",
                    episode=episode,
                    advice=report["full_advice"],
                    reads=report["reads"],
                    timings=report["timings"],
                    proposal=report.get("proposal"),
                    actions=steps,
                )
                self.review = None
                if plan:
                    self.ledger.acknowledge(episode, actions=steps)
                    question = case.brief["original_question"]
                    self.plan = dict(
                        plan,
                        quest=self.scope["quest"],
                        subject=target_step["args"]["target"]
                        if target_step
                        else question.get("subject") or question.get("quest") or steps[0]["skill"],
                        advice=report["full_advice"],
                    )
                    self.audit("subgoal_started", episode=episode, **self.summary())
                self._defer(episode, "plan" if plan else "no_actions")
        except (Superseded, asyncio.CancelledError) as exc:
            if self.admitted:
                self.review = None
                self._defer(episode, "cancelled")
            self.audit("consultation_cancelled", episode=episode)
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:
            self.review = None
            # The CPU loop and survival controller must survive a failed tool or backend.
            self._defer(episode, "failed")
            self.audit(
                "consultation_failed",
                episode=episode,
                error=type(exc).__name__,
                detail=str(exc)[:200],
            )

    async def _investigate(self, case):
        case.automatic = True
        episode = case.brief["episode"]
        remaining = INFERENCE_SECONDS
        async with httpx.AsyncClient() as client:

            async def publish(state):
                if self.dashboard:
                    with suppress(httpx.HTTPError):
                        await client.post(
                            self.dashboard.rstrip("/") + "/api/consultation", json=state, timeout=2
                        )

            async def turn(payload):
                nonlocal remaining
                async with self.admission.lease(
                    self.ledger.owner, planner=False, lane="consultation"
                ) as slot:
                    if not self.scope or (not self.review and not self.ledger.pending()):
                        raise Superseded
                    self.admitted = True
                    self.audit(
                        "consultation_admitted",
                        episode=episode,
                        queue_seconds=slot.queue_seconds,
                        translating="format" in payload,
                        free_slots=case.brief.get("free_slots"),
                        declined_skill=(case.brief.get("declined_plan") or {}).get("skill"),
                    )
                    start = time.monotonic()
                    try:
                        task = "Reviewing results" if self.review else "Investigating"
                        if "format" in payload:
                            task = "Planning next steps"
                        detail = shared_model.blocker(
                            case.brief["original_question"], case.brief["signals"]
                        )
                        async with asyncio.timeout(remaining):
                            return await slot.run(
                                lambda: self._request(client, payload),
                                activity=(case.name, self.model, task, detail),
                            )
                    finally:
                        remaining -= time.monotonic() - start

            retried = False

            async def chat(payload):
                nonlocal retried
                messages = payload["messages"]
                reads = [m for m in messages if m["role"] == "tool"]
                try:
                    response = await turn(payload)
                except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                    if (
                        retried
                        or remaining <= 0
                        or (
                            isinstance(exc, httpx.HTTPStatusError)
                            and exc.response.status_code < 500
                        )
                    ):
                        raise
                    # Ollama may reject malformed tool XML before returning a message.
                    reason = type(exc).__name__
                else:
                    calls = response["message"].get("tool_calls") or []
                    if response.get("done_reason") == "length":
                        reason = "length"
                    elif len(calls) > consultation.BUDGET - len(reads):
                        reason = "read_limit"
                    else:
                        return response
                    if retried or "format" in payload:
                        raise ValueError(f"Consultation exceeded {reason}")

                # Never execute an excess batch or accept a truncated answer.
                # Retry at most once across the entire investigation and submit
                # a new ticket, sharing the original time and evidence budgets.
                retried = True
                summarize = any(
                    m.get("tool_name") not in {"read_skill", "read_manual"}
                    and json.loads(m["content"]).get("rows")
                    for m in reads
                )
                retry = payload.copy()
                if summarize:
                    retry.pop("tools", None)
                    retry["think"] = False
                    instruction = "No more tools. Give final advice from the evidence already read."
                else:
                    instruction = "Retry in the requested format. Use at most one tool."
                retry["messages"] = [*messages, dict(role="user", content=instruction)]
                self.audit(
                    "consultation_retry", episode=episode, summarizing=summarize, error=reason
                )
                response = await turn(retry)
                if response.get("done_reason") == "length" or (
                    summarize and response["message"].get("tool_calls")
                ):
                    raise ValueError("Incomplete consultation retry")
                return response

            # The queue can include evidence for several simultaneous problems.
            # Use one focus for both turns, including follow-ups.
            case.brief["original_question"] = subgoals.focus(case.brief)
            report = await consultation.consult(case, self.model, chat, publish, timeout=MAX_AGE)
            answer = json.dumps(
                subgoals.selection(case.brief, report["full_advice"]), ensure_ascii=False
            )
            messages = [
                dict(
                    role="system",
                    content=subgoals.INSTRUCTIONS + subgoals.adviser_reference(self.specs),
                ),
                dict(role="user", content=answer),
            ]
            response = await chat(
                dict(
                    model=self.model,
                    stream=False,
                    think=False,
                    format=subgoals.adviser_format(self.specs),
                    options=dict(num_ctx=FLEET_CONTEXT, num_predict=384, temperature=0, seed=42),
                    messages=messages,
                )
            )
            content = response["message"]["content"]
            report["proposal"] = json.loads(content)
            plan = subgoals.parse(report["proposal"], report["full_advice"], self.specs)
            if self.specs and not plan and report["proposal"].get("actions"):
                self.audit("consultation_rejected", episode=episode, proposal=report["proposal"])
                raise ValueError(
                    "Invalid adviser steps. A persistent exploration objective must be last."
                )
            return report, plan

    async def _request(self, client, payload):
        if transport := broker_client.transport.get():
            async with httpx.AsyncClient(transport=transport) as broker:
                async with asyncio.timeout(120):
                    resp = await broker.post(broker_client.CHAT, json=payload)
        else:
            resp = await client.post(broker_client.CHAT, json=payload, timeout=120)
        return resp.raise_for_status().json()

    def unavailable(self, reason):
        self.plan["last_rejection"] = dict(reason=reason)
        self._finish("method unavailable")

    def objective(self, state):
        if not self.plan or not self._current(state):
            return
        step = subgoals.objective(self.plan)
        if not step:
            return
        args = step["args"]
        if search_satisfied(state, args["target"], args["target_kind"]):
            self._finish("target observed")
            return
        char = state["character"]
        if char["alive"] and not char.get("in_combat") and not state.get("transport"):
            return step

    def suggestions(self, state):
        if self.plan and subgoals.objective(self.plan):
            return
        if not self.plan or not self._current(state):
            return
        if state["character"].get("in_combat") or state.get("transport"):
            return
        self.plan["skipped"] += 1
        step = self.plan["actions"][self.plan["cursor"]]
        yield self.scope["episode"], self.plan, step

    def selected(self, episode, op, control):
        self.chosen = (episode, op.skill, op.inputs.copy())
        self.plan["pending_result"] = True
        self._save()
        self.audit(
            "consultation_selected",
            episode=episode,
            skill=op.skill,
            args=op.inputs,
            without_proposal=control,
        )

    def result(self, action, args, status, effects, state=None, before=None):
        chosen, self.chosen = self.chosen, None
        if not chosen or not self.plan or chosen != (self.scope["episode"], action, args):
            return
        self.plan.pop("pending_result", None)
        verified, outcome = subgoals.advance(
            self.plan,
            action,
            status,
            effects,
            state or {"character": {}},
            before or {"character": {}},
        )
        self.ledger.record_trial(chosen[0], action, args, status, verified)
        self.audit(
            "consultation_result",
            episode=chosen[0],
            skill=action,
            args=args,
            status=status,
            verified=verified,
            finished=bool(outcome),
            subgoal=self.summary(),
        )
        if outcome:
            self._finish(outcome)
        else:
            self._save()
