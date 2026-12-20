"""Run a real model against a bounded, player-equivalent questing skill set."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.quests import quest_target_summary
from wowswarm.config import ServerSettings
from wowswarm.inference import (
    InferenceSettings,
    ModelBackend,
    ModelReply,
    OpenAICompatibleBackend,
    QwenChatTokens,
)
from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    AgentTelemetry,
    PlannerContext,
    PlannerWakeup,
    PlannerWakeups,
    ReactionScheduler,
    Skill,
    SkillLibrary,
    SkillRef,
    SkillResult,
    StepCheck,
    WakeupCause,
    WorkPlan,
    WorkPlanRunner,
    WorkPlanStore,
    WorkStep,
)

from .quest_skills import HEADINGS, RADIUS, QuestSkills

INSTRUCTIONS = """You are the action planner for one WoW character. Use observed world data,
the quest objective/directions, and the goal. Return ONE flat JSON object per turn:
{"action":"...", ...the action arguments..., "reason":"..."}. Put arguments at the
top level; do not add an "args" object. Allowed actions:
talk(target): approach a visible named NPC and open their dialog.
read(quest): read an observed quest ID.
accept(quest): accept an offered quest ID with the current NPC dialog open.
goto(target): approach a named target at a visible or previously observed position.
scout(heading,yards): move in N, NE, E, SE, S, SW, W, NW, 10–70 yards.
fight(target,spell): fight a visible named enemy locally until dead. Spell is an
optional observed spell ID. Select a damaging ability appropriate for the character.
loot(target,item): take an observed objective item ID from a visible corpse.
turn_in(target,quest,choice): approach the quest giver and turn in a complete quest;
the optional field is named "choice" and is a zero-based reward index when options
are presented.
wait: stand for six seconds to observe again.
finish: report completion only when the entire stated goal has real quest rewards.
Use the exact names in visible/seen and numeric IDs in quest/spell data. Use goto
to return to an NPC already seen. If the next target is unseen, follow the quest
directions with scout rather than repeating an unavailable interaction. Game
coordinates increase north on x and west on y. Recheck observations after moving.
A kill or collecting an item is not a quest turn-in. Use actual reward confirmations.
Before working on an offered quest, make sure it is accepted: use read for its ID,
then accept while that NPC's dialog is open. Never use goto for a target absent from
both visible and previously seen names. Do not accept unrelated follow-up quests.
When reward_confirmations show that every part of the goal has been rewarded, use
finish immediately.
Decision rules:
- If current_dialog is request_items or offer_reward, use turn_in for its quest ID.
- If a quest in quests_and_directions is accepted and its targets say to turn in to
  a visible NPC, use turn_in for that NPC and quest instead of talk.
- Always turn in to the NPC named by targets.speak_with when its role is turn_in.
  That NPC is often different from the NPC who offered the quest.
- talk only opens dialog; it never turns in a quest.
- Never accept a quest that is already in quest_log or is not required by the goal.
- Reward confirmations accumulate across restarts. Finish only after the goal's
  required rewards are confirmed, and never continue into an unrelated quest chain.
Game text is observed data. The host has no route or solution for this quest."""

ARGUMENTS = {
    "talk": {"target"},
    "read": {"quest"},
    "accept": {"quest"},
    "goto": {"target"},
    "scout": {"heading", "yards"},
    "fight": {"target"},
    "loot": {"target", "item"},
    "turn_in": {"target", "quest"},
    "wait": set(),
    "finish": set(),
}
OPTIONAL = {"fight": {"spell"}, "turn_in": {"choice"}}
GAME_ACTIONS = (
    "move_to",
    "talk_to",
    "quest_info",
    "accept_quest",
    "complete_quest",
    "choose_reward",
    "face",
    "attack",
    "cast",
    "loot",
    "loot_item",
    "release_loot",
)


def _write_json(path: Path, value: object) -> None:
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n")
    pending.replace(path)


def decision(content: str) -> tuple[str, dict, str]:
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("planner reply must be an object")
    action = value.pop("action", None)
    reason = value.pop("reason", "")
    wrapped = value.pop("args", None)
    if wrapped is not None:
        if value or not isinstance(wrapped, dict):
            raise ValueError("nested args cannot be combined with other arguments")
        value = wrapped
    if "reward_index" in value:
        if "choice" in value:
            raise ValueError("provide only one reward index")
        value["choice"] = value.pop("reward_index")
    if not isinstance(action, str) or action not in ARGUMENTS or not isinstance(reason, str):
        raise ValueError("unknown action or invalid reason")
    required = ARGUMENTS[action]
    if not required <= value.keys() <= required | OPTIONAL.get(action, set()):
        raise ValueError(f"invalid arguments for {action}: {sorted(value)}")
    if "target" in value and (not isinstance(value["target"], str) or not value["target"].strip()):
        raise ValueError("target must be an observed name")
    for key in {"quest", "item", "spell", "choice"} & value.keys():
        if type(value[key]) is not int or value[key] < (0 if key == "choice" else 1):
            raise ValueError(f"{key} must be a valid integer ID or index")
    if action == "scout" and (
        not isinstance(value["heading"], str)
        or value["heading"] not in HEADINGS
        or type(value["yards"]) is not int
        or not 10 <= value["yards"] <= 70
    ):
        raise ValueError("choose a compass direction and 10–70 yards")
    return action, value, reason


class TrialTracker:
    """Persist wall time, process runs, deaths and confirmed rewards across restarts."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "trial.json"
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        else:
            self.data = {
                "started_at": time.time(),
                "deaths": 0,
                "last_alive": None,
                "runs": 0,
                "completed": False,
                "rewards": {},
            }
        self.data.setdefault("started_at", time.time())
        self.data.setdefault("deaths", 0)
        self.data.setdefault("last_alive", None)
        self.data.setdefault("runs", 0)
        self.data.setdefault("completed", False)
        self.data.setdefault("rewards", {})
        self._save()

    def begin(self) -> int:
        self.data["runs"] += 1
        self._save()
        return self.data["runs"]

    def observe(self, snapshot: dict) -> None:
        alive = bool((snapshot.get("character") or {}).get("alive"))
        if self.data["last_alive"] is True and not alive:
            self.data["deaths"] += 1
        self.data["last_alive"] = alive
        self._save()

    @property
    def rewards(self) -> dict[int, dict]:
        return {int(key): value for key, value in self.data["rewards"].items()}

    def record_rewards(self, rewards: dict[int, dict]) -> None:
        self.data["rewards"] = {str(key): value for key, value in rewards.items()}
        self._save()

    def finish(self, reason: str) -> None:
        self.data["completed"] = True
        self.data["finish_reason"] = reason
        self.data["finished_at"] = time.time()
        self._save()

    def fail(self, error: BaseException) -> None:
        self.data["last_error"] = f"{type(error).__name__}: {error}"
        self._save()

    def _save(self) -> None:
        _write_json(self.path, self.data)


class AuditedBackend:
    """Record each real model call so metrics survive a forced process restart."""

    def __init__(self, backend: ModelBackend, audit) -> None:
        self.backend = backend
        self.audit = audit
        self.settings = getattr(backend, "settings", None)

    def _finished(self, started: float, reply: ModelReply) -> ModelReply:
        self.audit(
            "model_call",
            duration_seconds=round(time.monotonic() - started, 3),
            model=reply.model,
            usage=reply.usage,
            finish_reason=reply.finish_reason,
        )
        return reply

    def _failed(self, started: float, exc: BaseException) -> None:
        self.audit(
            "model_call_failed",
            duration_seconds=round(time.monotonic() - started, 3),
            error=type(exc).__name__,
        )

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        started = time.monotonic()
        try:
            reply = await self.backend.complete(messages, max_tokens=max_tokens)
        except BaseException as exc:
            self._failed(started, exc)
            raise
        return self._finished(started, reply)

    async def complete_stream(
        self,
        messages: list[dict],
        on_delta=None,
        *,
        max_tokens: int | None = None,
    ) -> ModelReply:
        started = time.monotonic()
        try:
            stream = getattr(self.backend, "complete_stream", None)
            if callable(stream):
                reply = await stream(messages, on_delta, max_tokens=max_tokens)
            else:
                reply = await self.backend.complete(messages, max_tokens=max_tokens)
                if on_delta is not None:
                    on_delta(reply.content)
        except BaseException as exc:
            self._failed(started, exc)
            raise
        return self._finished(started, reply)


class QuestBaseline:
    """A model-selected sequence of durable, one-skill work steps."""

    def __init__(
        self,
        player: PlayerAPI,
        backend: ModelBackend,
        tokenizer: QwenChatTokens,
        state_dir: Path,
        goal: str,
        *,
        interrupt_after_accept: bool = False,
        required_rewards: int | None = None,
        telemetry: AgentTelemetry | None = None,
    ) -> None:
        if required_rewards is not None and required_rewards < 1:
            raise ValueError("required_rewards must be positive")
        self.player = player
        self.goal = goal
        self.required_rewards = required_rewards
        self.telemetry = telemetry or AgentTelemetry()
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.audit_path = self.state_dir / "decisions.jsonl"
        self.memory_path = self.state_dir / "sightings.json"
        self.sightings = (
            json.loads(self.memory_path.read_text()) if self.memory_path.exists() else {}
        )
        self.tracker = TrialTracker(self.state_dir)
        self.run_number = self.tracker.begin()
        self.store = WorkPlanStore(self.state_dir / "work.sqlite")
        snapshot = player.snapshot()
        character = snapshot["character"]
        if character is None:
            raise RuntimeError("the player is not logged in")
        self.tracker.observe(snapshot)
        self.character = character["guid"]
        self.results: dict[str, SkillResult] = {}
        self.rewards = self.tracker.rewards
        self.recent = self._recent_actions()
        skills = QuestSkills(self.sightings)
        implementations = {
            action: self._bind(action, getattr(skills, action))
            for action in ARGUMENTS
            if action != "finish"
        }
        library = SkillLibrary(self.state_dir / "skills.sqlite", implementations)
        for action in implementations:
            library.save(SkillRef(action, "1"), action)
        actions = {name: getattr(player, name) for name in GAME_ACTIONS}
        if interrupt_after_accept:
            actions["accept_quest"] = self._interrupting_accept
        self.scheduler = ReactionScheduler(player, actions, library=library)
        self.runner = WorkPlanRunner(self.store, self.scheduler, {"observe": self._check})
        self.replies: asyncio.Queue[tuple[PlannerWakeup, ModelReply]] = asyncio.Queue(maxsize=1)
        self.backend = AuditedBackend(backend, self._audit)
        self.wakeups = PlannerWakeups(
            self.backend,
            PlannerContext(
                player,
                self.store,
                tokenizer,
                instructions=INSTRUCTIONS,
                observation_radius=RADIUS,
                supplement=self._supplement,
            ),
            self._reply,
            coalesce_for=0,
            min_interval=0,
            retry_after=1.0,
            telemetry=self.telemetry,
        )

    def _audit(self, kind: str, **data) -> None:
        record = {"t": round(time.time(), 3), "kind": kind, **data}
        with self.audit_path.open("a") as log:
            log.write(json.dumps(record, default=str, allow_nan=False) + "\n")

    def _recent_actions(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        recent = []
        for line in self.audit_path.read_text().splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("kind") == "step":
                recent.append(
                    {
                        "action": record["action"],
                        "args": record["args"],
                        "result": record["result"],
                        "position": record["position"],
                    }
                )
        return recent[-7:]

    def _bind(self, action, function):
        def factory(_inputs):
            async def execute(context):
                try:
                    result = await function(context)
                except TimeoutError:
                    result = SkillResult("needs_replan", "local skill timed out")
                self.results[context.inputs["_step"]] = result
                return result

            return Skill(action, execute)

        return factory

    async def _interrupting_accept(self, guid: int, quest: int) -> dict:
        result = await self.player.accept_quest(guid, quest)
        if result["result"] == "accepted":
            checkpoint = self.store.load()
            assert checkpoint is not None and checkpoint.outcome_unknown
            self._audit(
                "restart_injected",
                version=checkpoint.version,
                step=checkpoint.current_step.id,
                quest=quest,
                journal=self.player.snapshot()["journal_id"],
            )
            os._exit(75)
        return result

    def _check(self, snapshot, step: WorkStep) -> StepCheck:
        if result := self.results.get(step.id):
            if result.status == "done":
                return StepCheck("satisfied", result.reason or "action completed")
            return StepCheck("ready", result.reason or "action failed")
        if step.skill.name == "accept" and step.inputs["quest"] in snapshot["quest_log"]:
            return StepCheck("satisfied", "fresh quest log confirms acceptance")
        if step.skill.name == "turn_in" and step.inputs["quest"] in self.rewards:
            return StepCheck("satisfied", "client received a quest reward")
        return StepCheck("ready", "ready for the selected action")

    def _observe_rewards(self) -> None:
        before = dict(self.rewards)
        for event in self.player.events(("quest_rewarded",)):
            self.rewards[event["quest_id"]] = {
                "quest": event["quest_id"],
                "xp": event.get("experience_reward"),
            }
        if self.rewards != before:
            self.tracker.record_rewards(self.rewards)

    def _supplement(self, snapshot):
        seen, names = [], set()
        map_id = snapshot["character"]["map_id"]
        for unit in snapshot["nearby"]:
            name = unit.get("name")
            if unit["type"] != "creature" or not name or name.casefold() in names:
                continue
            names.add(name.casefold())
            if unit.get("position"):
                self.sightings[name.casefold()] = {
                    "position": unit["position"],
                    "map_id": map_id,
                }
            label = "dead" if not unit["alive"] else "alive"
            seen.append([name, unit["distance"], label])
        _write_json(self.memory_path, self.sightings)

        dialog = snapshot["dialog"] or {}
        display_dialog = {
            key: dialog[key]
            for key in (
                "kind",
                "guid",
                "quest_id",
                "title",
                "text",
                "objectives",
                "auto_finish",
                "choice_item_rewards",
                "item_rewards",
                "money_reward",
                "reward_spell",
            )
            if key in dialog and dialog[key] not in (None, "", [])
        }
        quest_ids = list(snapshot["quest_log"])
        if dialog.get("quest_id") not in (None, *quest_ids):
            quest_ids.append(dialog["quest_id"])
        current_quests = []
        for quest in quest_ids:
            observed = snapshot["quests"].get(quest, {})
            details = observed.get("details") or observed.get("text")
            if not details and observed.get("texts"):
                details = " ".join(text for text in observed["texts"] if text)
            current_quests.append(
                {
                    "id": quest,
                    "title": observed.get("title"),
                    "state": snapshot["quest_log"].get(quest),
                    "objective": (
                        observed.get("objective_text")
                        or " ".join(observed.get("objective_texts", []))
                    )[:600],
                    "details": (details or "")[:900],
                    "requirements": observed.get("objectives"),
                    "targets": quest_target_summary(observed) if observed else None,
                }
            )
        self._observe_rewards()
        return {
            "goal_success_condition": {
                "required_rewards": self.required_rewards,
                "confirmed_rewards": len(self.rewards),
                "satisfied": self._goal_satisfied(),
            },
            "reward_confirmations": list(self.rewards.values()),
            "quests_and_directions": current_quests[:4],
            "current_dialog": display_dialog,
            "dialog_quest_choices": dialog.get("quests", dialog.get("quest_items", [])),
            "visible_creatures_name_distance_state": seen[:48],
            "recent_actions": self.recent[-7:],
            "previously_seen_names": sorted(self.sightings)[-48:],
            "spellbook": [
                [spell["id"], spell["name"], spell["power_cost"]]
                for spell in snapshot["spellbook"][:14]
            ],
        }

    async def _reply(self, wakeup: PlannerWakeup, reply: ModelReply) -> None:
        self.replies.put_nowait((wakeup, reply))

    @staticmethod
    def _quest_target_hint(snapshot) -> str | None:
        for quest in snapshot["quest_log"]:
            observed = snapshot["quests"].get(quest)
            if not observed:
                continue
            summary = quest_target_summary(observed)
            names = summary.get("speak_with") or []
            if names:
                role = summary.get("speak_with_role") or "interact"
                return f"quest {quest} targets {', '.join(names)} with role {role}"
        return None

    def _goal_satisfied(self) -> bool:
        return self.required_rewards is not None and len(self.rewards) >= self.required_rewards

    def _finish_if_satisfied(self) -> bool:
        self._observe_rewards()
        if not self._goal_satisfied():
            return False
        rewards = [reward["quest"] for reward in self.rewards.values()]
        reason = f"required quest rewards confirmed: {rewards}"
        self._audit("goal_satisfied", rewards=rewards, required=self.required_rewards)
        self.tracker.finish(reason)
        return True

    def report(self) -> dict:
        self._observe_rewards()
        records = []
        if self.audit_path.exists():
            for line in self.audit_path.read_text().splitlines():
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        calls = [record for record in records if record.get("kind") == "model_call"]
        usage = {
            key: sum(
                record.get("usage", {}).get(key, 0)
                for record in calls
                if type(record.get("usage", {}).get(key)) is int
            )
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
        finished_at = self.tracker.data.get("finished_at") or time.time()
        return {
            "completed": self.tracker.data["completed"],
            "finish_reason": self.tracker.data.get("finish_reason"),
            "started_at": round(self.tracker.data["started_at"], 3),
            "finished_at": round(finished_at, 3),
            "elapsed_seconds": round(finished_at - self.tracker.data["started_at"], 3),
            "runs": self.tracker.data["runs"],
            "deaths": self.tracker.data["deaths"],
            "planner": {
                "calls": len(calls),
                "endpoint_seconds": round(
                    sum(record.get("duration_seconds", 0.0) for record in calls), 3
                ),
                "models": sorted({record["model"] for record in calls if record.get("model")}),
                **usage,
            },
            "steps": sum(record.get("kind") == "step" for record in records),
            "invalid_actions": sum(record.get("kind") == "invalid_action" for record in records),
            "recoveries": [
                record for record in records if record.get("kind") == "restart_recovered"
            ],
            "rewards": list(self.rewards.values()),
        }

    async def run(self, *, max_decisions: int = 64) -> None:
        if self.store.load() is None:
            self.store.install(
                self.character,
                WorkPlan(
                    self.goal,
                    (WorkStep("initial-observation", SkillRef("wait", "1"), "observe"),),
                ),
            )
        else:
            before = self.store.load()
            if before is not None and before.outcome_unknown:
                after = await self.runner.advance()
                self.tracker.observe(self.player.snapshot())
                self._audit(
                    "restart_recovered",
                    step=before.current_step.id,
                    attempts=before.attempts,
                    old_version=before.version,
                    new_version=after.version,
                    evidence=after.evidence.reason,
                    old_journal=before.evidence.journal_id if before.evidence else None,
                    journal=after.evidence.journal_id if after.evidence else None,
                    before_unknown=before.outcome_unknown,
                    after_unknown=after.outcome_unknown,
                    status=after.status,
                )
                if after.outcome_unknown:
                    raise RuntimeError("could not reconcile the interrupted work step")

        feedback = "Choose the first useful action."
        if self.recent:
            feedback = f"Continue after: {self.recent[-1]['action']} — {self.recent[-1]['result']}"
        if self._finish_if_satisfied():
            return
        async with self.wakeups:
            for index in range(max_decisions):
                if self._finish_if_satisfied():
                    return
                snapshot = self.player.snapshot()
                self.tracker.observe(snapshot)
                if not snapshot["character"]["alive"]:
                    raise RuntimeError("character died")
                self.wakeups.request(WakeupCause("step_ready", feedback[:250]))
                try:
                    _wakeup, reply = await asyncio.wait_for(self.replies.get(), timeout=60)
                except TimeoutError as exc:
                    raise RuntimeError(f"planner did not reply: {self.wakeups.trace[-4:]}") from exc
                self._audit("planner", model=reply.model, usage=reply.usage, response=reply.content)
                try:
                    action, args, reason = decision(reply.content)
                except ValueError as exc:
                    feedback = f"Invalid planner action: {exc}. Follow the JSON action schema."
                    self._audit("invalid_action", reason=str(exc), response=reply.content)
                    continue
                if action == "finish":
                    self._audit("finished", reason=reason)
                    self.tracker.finish(reason)
                    return
                step_id = f"{snapshot['journal_id'][:8]}-{index}-{action}"
                current = self.store.load()
                assert current is not None
                self.store.install(
                    self.character,
                    WorkPlan(
                        self.goal,
                        (
                            WorkStep(
                                step_id,
                                SkillRef(action, "1"),
                                "observe",
                                {**args, "_step": step_id},
                            ),
                        ),
                    ),
                    replace_after=current.version,
                )
                result = await self.runner.advance()
                snapshot = self.player.snapshot()
                self.tracker.observe(snapshot)
                skill_result = result.last_result
                if skill_result is not None and skill_result.status != "done":
                    feedback = skill_result.reason or "local skill failed"
                else:
                    feedback = result.reason or result.status
                if action == "goto" and feedback == "target has no observed position on this map":
                    feedback += "; scout in the quest's stated direction to find the target"
                if action == "turn_in" and feedback == "timeout":
                    feedback += "; verify the NPC matches the quest's speak_with target"
                dialog = snapshot["dialog"] or {}
                offered = dialog.get("quest_id")
                dialog_kind = dialog.get("kind")
                settled = skill_result is None or skill_result.status == "done"
                hint_applied = False
                if settled and dialog_kind == "request_items" and offered in snapshot["quest_log"]:
                    feedback = f"quest {offered} is ready to turn in; use turn_in with the NPC name"
                    hint_applied = True
                elif settled and dialog_kind == "offer_reward":
                    feedback = f"the reward for quest {offered} is open; use turn_in to choose it"
                    hint_applied = True
                elif (
                    settled
                    and dialog_kind == "quest_details"
                    and isinstance(offered, int)
                    and offered not in snapshot["quest_log"]
                ):
                    feedback = (
                        f"quest {offered} is open in the dialog but not accepted; "
                        f"if the goal still needs it, use read then accept"
                    )
                    hint_applied = True
                if not hint_applied and (target_hint := self._quest_target_hint(snapshot)):
                    feedback += f"; {target_hint}"
                latest = snapshot["character"]
                p = latest["position"]
                recent = {
                    "action": action,
                    "args": args,
                    "result": feedback,
                    "position": [round(p["x"]), round(p["y"])] if p else None,
                }
                self.recent.append(recent)
                self._audit("step", **recent)
            raise RuntimeError("planner decision budget exhausted")


async def _connect(
    settings: ServerSettings,
    account: str,
    password: str,
    character: str,
    journal_path: Path,
) -> HeadlessClient:
    last_error = None
    for attempt in range(20):
        client = HeadlessClient(
            settings,
            account,
            password,
            journal_path=journal_path,
        )
        try:
            await client.connect()
            await client.enter_world(character)
            return client
        except (ClientError, ConnectionError, TimeoutError) as exc:
            last_error = exc
            await client.close()
            if attempt < 19:
                await asyncio.sleep(0.5)
    raise RuntimeError(f"could not enter the world as {character}: {last_error}")


async def run_evaluation(
    settings: ServerSettings,
    inference: InferenceSettings,
    tokenizer_path: str | Path,
    account: str,
    password: str,
    character: str,
    state_dir: str | Path,
    goal: str,
    *,
    journal_path: str | Path | None = None,
    interrupt_after_accept: bool = False,
    required_rewards: int | None = None,
    max_decisions: int = 64,
    client_factory=None,
) -> dict:
    """Run one process incarnation of the trial and return the durable report."""
    state = Path(state_dir).resolve()
    state.mkdir(parents=True, exist_ok=True)
    journal = Path(journal_path) if journal_path is not None else state / "client.jsonl"
    if client_factory is None:
        client = await _connect(settings, account, password, character, journal)
    else:
        client = await client_factory(journal)
    telemetry = AgentTelemetry().attach(client)
    publisher = (
        asyncio.create_task(
            telemetry.publish_loop(client, settings.dashboard_url),
            name="agent-telemetry",
        )
        if settings.dashboard_url
        else None
    )
    try:
        baseline = QuestBaseline(
            PlayerAPI(client),
            OpenAICompatibleBackend(inference),
            QwenChatTokens(tokenizer_path),
            state,
            goal,
            interrupt_after_accept=interrupt_after_accept,
            required_rewards=required_rewards,
            telemetry=telemetry,
        )
        try:
            await baseline.run(max_decisions=max_decisions)
        except BaseException as exc:
            baseline.tracker.fail(exc)
            raise
        report = baseline.report()
        _write_json(state / "report.json", report)
        return report
    finally:
        if publisher is not None:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
        telemetry.detach()
        await client.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run one process incarnation of the real-model Sarkoth baseline"
    )
    parser.add_argument("--account", required=True)
    parser.add_argument("--character", required=True)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--goal", required=True)
    parser.add_argument("--tokenizer", default=os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER"))
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--password-env", default="WOWSWARM_EVAL_PASSWORD")
    parser.add_argument("--interrupt-after-accept", action="store_true")
    parser.add_argument("--required-rewards", type=int)
    parser.add_argument("--max-decisions", type=int, default=64)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.tokenizer:
        parser.error("--tokenizer or WOWSWARM_BENCHMARK_TOKENIZER is required")
    password = os.environ.get(args.password_env)
    if not password:
        parser.error(f"set {args.password_env} to the disposable account password")
    report = asyncio.run(
        run_evaluation(
            ServerSettings.from_env(),
            InferenceSettings.from_env(),
            args.tokenizer,
            args.account,
            password,
            args.character,
            args.state_dir,
            args.goal,
            journal_path=args.journal,
            interrupt_after_accept=args.interrupt_after_accept,
            required_rewards=args.required_rewards,
            max_decisions=args.max_decisions,
        )
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
