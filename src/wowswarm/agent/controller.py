"""The model/policy loop for one player (REQUIREMENTS.md R3-R13, R25-R27)."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import inspect
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from wowswarm.agent.activity import build_activity
from wowswarm.agent.backend import InferenceError, InferenceUnavailable, ModelBackend
from wowswarm.agent.memory import AgentMemory, MemoryUpdate, SkillDraft, validate_skill
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.policy import GameAPI, Limits, start_policy
from wowswarm.policy.api import METHODS, SNAPSHOTS

DEFAULT_POLICY_TIMEOUT = 45.0
MIN_POLICY_TIMEOUT = 30.0
MAX_POLICY_TIMEOUT = 120.0
MAX_POLICY_SOURCE_CHARS = 100_000
COMPACT_EVENT_TEXT_CHARS = 160

NOISY_EVENT_KINDS = frozenset(
    [
        "appeared",
        "disappeared",
        "unit_changed",
        "move_started",
        "move_heartbeat",
        "move_finished",
        "melee",
        "spell_damage",
    ]
)

SYSTEM_PROMPT = """You are one player in a private World of Warcraft 1.12.1 server.
You control exactly one game client and character. You only know what this client
has observed. Do not assume access to server files, databases, other characters'
state, GM tools, or observer data. You may communicate only by /say and mail.

You write async Python policies that the host runs in a sandbox. A policy is the
only way you control the character; it runs until it returns, errors, times out,
or the host interrupts it for an important observation. The host gives you its
exit report, logs, failed actions, and a deterministic summary of observations
since your previous call. You may query the underlying journal before deciding.

Reply with one JSON object and no prose. Use one of these forms.
Keep the entire reply under 1,200 tokens and write short policies (normally under
6,000 characters). If a policy needs more, do less in this run and continue later.
Before returning a policy, make sure every bracket and quote is closed. Prefer a
few simple steps and plain string logs over nested f-strings.

1. Inspect the journal since the previous model call:
{
  "action": "query_journal",
  "kinds": ["chat", "quest_accepted"],
  "since": 0,
  "until": 0,
  "limit": 200,
  "reason": "why these details are needed"
}
Omit kinds to query every allowed event. Since/until must stay inside the current
observation interval. Only /say chat is available.

2. Inspect the source of one of your saved skills:
{"action": "inspect_skill", "name": "skill_name"}

3. Run a policy:
{
  "action": "run_policy",
  "intent": "one concrete thing this policy is trying to do",
  "plan": ["short current plan step"],
  "expectation": "what you expect the server and client to show",
  "policy": "async def policy(g):\\n    ...",
  "params": {},
  "timeout": 45,
  "memory_updates": [
    {"kind": "semantic", "text": "belief learned from your own experience"}
  ],
  "save_skill": {
    "name": "short_snake_name",
    "description": "what reusable behavior this parameterized policy performs",
    "parameters": ["parameter_name"]
  }
}
Memory kinds are episodic, semantic, procedural and social. Keep only durable
lessons or beliefs; do not copy the whole journal. Timeout is 30 to 120 seconds.
save_skill is optional. The policy signature must include exactly those named
parameters, and the host saves or updates the skill only after the policy runs
successfully. Skills remain private to this agent.

4. Reuse one of your saved skills with new parameters:
{
  "action": "run_skill",
  "name": "short_snake_name",
  "params": {"parameter_name": "value"},
  "intent": "why this saved behavior applies now",
  "plan": ["use the saved skill"],
  "expectation": "what should change",
  "timeout": 45,
  "memory_updates": []
}
The context lists only this agent's skill names, descriptions, declared
parameters and success/failure counts. Inspect a source before editing it; run a
revised policy with the same save_skill.name to update it only on success.
Skill success counts only mean the policy returned after its actions; they do not
prove game progress. Check report.progress and stuck_analysis before reusing a
skill that produced no client-observed change.

5. Stop when your goal is complete:
{"action": "finish", "summary": "what the client observed that completes it"}
Finishing is not authoritative: the host and server game state decide outcomes.

The policy API is intentionally small. Its exact current surface is:

__API_REFERENCE__

Snapshot values:
- g.me: this character's detached description and position, or None before login.
- g.quests: mapping of integer quest id to the latest quest-giver details this
  client received. It is populated by talking to an NPC and quest_details.
- g.quest_log: mapping of accepted quest id to title, objective counts,
  complete/failed flags and timer.
- g.inventory: item GUID strings, entry ids, types and observed stack counts.
- g.mails: this character's received letters; loot_window and dialog are the
  current PC windows; party and raid_targets follow visibility rules.
- context.client_state.visible_quest_givers lists nearby visible quest-giver
  candidates: creatures with npc_flags & 2 and gameobjects with
  gameobject_type == 2. Before each model call the controller asks the server
  for their status within a bounded limit and adds quest_status and
  quest_marker, like the markers a normal client draws. yellow_exclamation means
  an available quest; gray_question_mark means an accepted quest still needs
  work; yellow_question_mark or blue_question_mark means a turn-in or repeatable
  turn-in; chat_bubble means a conversation; none means no visible marker. The
  same fields also appear on matching nearby objects when their status is known.
  If no visible quest giver shows yellow_exclamation, explore along roads,
  settlements, and nearby areas and observe again instead of repeatedly talking
  to the same NPC.
- context.client_state.current_quest_offers lists quest ids visible in the
  current dialogue and not already accepted; it can be empty before talking.
- context.client_state.quest_targets maps accepted quest ids to objective text
  and structured targets: speak_with names, kill creature ids and required item
  ids plus their observed counts. These are parsed only from the quest_info this
  client received.
- context.client_state.quests is refreshed with quest_info for every accepted
  quest, so its title, details, objective_text, end_text, structured objectives
  and objective_texts are available before writing a policy. Read the actual
  quest text and objective targets before choosing actions. The context includes
  only accepted quests and current dialogue offers; use g.quests inside a policy
  for any other previously seen id. If an id is already
  in quest_log, accepting it again is a no-op failure; read its objective and
  work on completion instead. g.quests retains previously seen quests, so do not
  choose next(iter(g.quests)) as the current offer. Use the quests list in the
  dialog returned by the latest talk_to.
- If g.quest_log is non-empty, work on an active quest objective before accepting
  more quests or searching for yellow_exclamation markers. context.active_quests
  repeats the accepted objective and targets at the top level for priority. Use
  quest_targets and the objective text to pick the required NPC, creature or
  item. For a named item such as wolf meat, find the nearby creature described
  by the objective, kill it, loot it, and stop when g.quest_log shows progress.
- context.stuck_analysis summarizes recent policy runs using only this client's
  observations. A policy report of finished means the code returned; it does not
  prove game progress. Check report.progress.changed and report.progress.changes
  (map, position, quest_log, xp, inventory). Movement that returns to a recently
  visited position is marked oscillation and is not progress. When stuck_analysis.stuck is true,
  do not repeat the same policy or intent. Re-read the objective text and
  targets, inspect visible_quest_givers and nearby observations, and choose a
  different concrete action such as moving to an objective target, exploring for
  another yellow_exclamation quest giver, attacking the required creature, or
  handling the required item.

Observed objects expose their GUID as a hexadecimal string such as "0x...". API
methods taking a GUID accept an int, that hexadecimal string, or the observed
object dictionary itself. Passing the observed object is simplest.
`g.nearby`, `g.nearest` and `g.journal` are synchronous: do not await them.
`g.journal(["chat"])` uses its kinds argument; there is no g.journal("events").
g.nearby(npc_flags=2) matches the quest-giver flag bit even when other NPC flags
are also set; g.nearby(npc_flags=2, quest_marker="yellow_exclamation") selects
visible quest givers with an available quest. Gameobject quest givers use
gameobject_type == 2.
For exploration, move to a position copied from an observed nearby object or a
valid position already observed in context. Do not use random numbers or invent
coordinates; a no_path or end is off the mesh means that destination is invalid.
For example:

    npc = g.nearest(name="Deputy Willem", radius=100)
    pos = npc["position"]
    moved = await g.move_to(pos["x"], pos["y"], pos["z"])
    if moved["result"] == "arrived":
        opened = await g.talk_to(npc)
        quest_id = opened.get("quest_id") if isinstance(opened, dict) else None
        if quest_id is None and isinstance(opened, dict):
            candidates = [
                item["quest_id"]
                for item in opened.get("quests", [])
                if item.get("quest_id") not in g.quest_log
            ]
            quest_id = candidates[0] if candidates else None
        if quest_id is not None and quest_id not in g.quest_log:
            accepted = await g.accept_quest(npc, quest_id)

Action results are dictionaries with "result". Failures add "reason" from the
server. Check results instead of assuming an action succeeded. A talk can expose
quests in g.quests; accept_quest waits for the quest log. complete_quest returns
an offer, request_reward if needed, and choose_reward(guid, quest_id, choice).
talk_to can return a gossip screen with a `quests` list, a single
`quest_details` screen with `quest_id`, or a `quest_list` screen. Handle the
screen shape the server actually returned; dialogue data comes from g.dialog.
`offer_reward` is not completion yet: always call choose_reward and check that
it returns a rewarded result. If complete_quest returns request_items with an
incomplete objective, the quest still needs normal gameplay before turn-in.
Choose the NPC for complete_quest from the refreshed objective text, not merely
the NPC that gave the quest. For an objective such as "Speak with Marshal
McBride", move to that observed NPC before complete_quest and choose_reward.
Exact success values matter: move_to uses result "arrived"; talk_to uses result
"opened" and a kind such as quest_details/gossip; accept_quest uses result
"accepted"; complete_quest uses kind "offer_reward" or "request_items"; and
choose_reward uses result "rewarded". Do not compare these results to "success".
Policy code cannot read this JSON context directly. Translate observed context
into policy arguments. If quest_targets[qid].speak_with is [name], write that
observed qid and name as literals in the policy: quest_id = <qid>,
target_name = "<name>"; find g.nearest(name=target_name, radius=150), move
there, then call complete_quest(target, quest_id) directly. Do not re-derive
quest_id from the target NPC's current dialogue, and do not call accept_quest;
the active quest is already in g.quest_log. Handle request_items/offer_reward.
For example, once quest 783 "A Threat Within" is already in g.quest_log and its
objective_text says "Speak with Marshal McBride.", do not accept quest 783 again.
Find Marshal McBride in observed nearby objects, move to him, call
complete_quest(marshal, 783), and choose_reward if offered.
Do not attack creatures for that delivery
objective, and do not return to the original quest giver unless target_name is
that giver. A quest id already in g.quest_log must skip accept_quest and go
straight to this objective workflow. If kill_creature_ids is nonempty, find one
observed creature with g.nearest(entry=<id>, radius=150), approach, attack until
dead or the quest log updates, then return to speak_with.
Talk, loot and mail interactions require close range. Move to the observed
position before talk_to or loot; when one reports timeout, check distance and
move as needed rather than assuming the NPC has no quests.
Read g.quest_info(quest_id), g.quest_log and nearby observations to decide where
to go; never invent server state that the client did not receive. Friendly
unit dictionaries with npc_flags & 2 are quest givers, though talking to another
nearby NPC is allowed. Game objects do not have npc_flags: use
unit.get("npc_flags", 0) when scanning heterogeneous nearby objects. The initial
world updates can arrive over the first seconds after
login: if an expected object is absent, await g.sleep(0.5) and observe again for
a bounded number of attempts before giving up.
Do not finish after merely accepting a quest. A completed goal must be supported
by the current client state, such as g.quest_log showing completion and the quest
disappearing after choose_reward, plus quest_rewarded in g.journal().
When the goal is to complete one quest, choose the finish action as soon as a
quest_rewarded result has arrived for your chosen quest. Do not accept the next
quest offered by that NPC; that starts a different goal. Other goals may continue.
When last_policy_report contains an error, do not repeat the failed expression;
change the policy based on its traceback, failed actions and current observations.
Policy imports are limited to bisect, collections, functools, heapq, itertools,
json, math, random, re and statistics. There is no file, network, process,
reflection or client-object access. Return plain data from the policy.

Act from your own observations. If an action failed, use the server's reason.
Keep the character safe and make one useful step at a time.
"""


def system_prompt() -> str:
    """Build the prompt from the deployed API so argument guidance cannot drift."""
    signatures = []
    for name in sorted(METHODS):
        function = getattr(GameAPI, name)
        mode = "async" if inspect.iscoroutinefunction(function) else "sync"
        signature = inspect.signature(function)
        signature = signature.replace(parameters=list(signature.parameters.values())[1:])
        signatures.append(f"- {mode} g.{name}{signature}")
    snapshots = ", ".join(f"g.{name}" for name in sorted(SNAPSHOTS))
    api = "\n".join(signatures) + f"\n- snapshots: {snapshots}"
    return SYSTEM_PROMPT.replace("__API_REFERENCE__", api)


class DecisionError(Exception):
    def __init__(self, message: str, *, journal_until: float | None = None) -> None:
        super().__init__(message)
        self.journal_until = journal_until


@dataclass(frozen=True)
class AgentLimits:
    default_policy_timeout: float = DEFAULT_POLICY_TIMEOUT
    max_quest_giver_queries: int = 8
    max_queries_per_call: int = 4
    max_query_events: int = 60
    max_inspect_skill_chars: int = 12_000
    memory_context: int = 8
    memory_chars: int = 300
    skill_context: int = 8
    skill_description_chars: int = 240
    episode_context: int = 5
    context_notable_events: int = 25
    nearby_context: int = 30
    quest_detail_chars: int = 1_000
    health_attention_ratio: float = 0.35
    inference_retry_initial: float = 2.0
    inference_retry_max: float = 60.0
    resume_game_server: bool = True
    reconnect_retry_initial: float = 1.0
    reconnect_retry_max: float = 30.0
    wake_on_say: bool = True
    wake_on_mail: bool = True
    wake_on_party_invite: bool = True
    wake_on_attack: bool = True
    attack_wake_cooldown: float = 10.0
    wake_on_low_health: bool = True
    progress_move_yards: float = 2.0
    oscillation_history: int = 8
    oscillation_radius_yards: float = 5.0
    stuck_no_progress_runs: int = 4
    stuck_repeated_policy_runs: int = 3


@dataclass(frozen=True)
class AgentDecision:
    action: str
    intent: str = ""
    plan: tuple[str, ...] = ()
    expectation: str = ""
    policy: str = ""
    params: dict | None = None
    timeout: float = DEFAULT_POLICY_TIMEOUT
    memory_updates: tuple[MemoryUpdate, ...] = ()
    query: dict | None = None
    summary: str = ""
    skill_name: str | None = None
    save_skill: SkillDraft | None = None


@dataclass
class AgentResult:
    reason: str
    model_calls: int = 0
    policy_runs: int = 0
    last_report: dict | None = None
    strategy: dict | None = None


@dataclass
class _Exchange:
    since: float
    until: float
    summary: dict
    decision: AgentDecision
    stuck_analysis: dict


def extract_json_object(text: str) -> dict:
    """Find the first JSON object in a model reply, tolerating think/fence wrappers."""
    start = text.find("{")
    decoder = json.JSONDecoder()
    while start >= 0:
        try:
            value, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            return value
        start = text.find("{", start + 1)
    raise DecisionError("model reply did not contain a JSON object")


def parse_decision(text: str) -> AgentDecision:
    data = extract_json_object(text)
    action = data.get("action")
    if action == "query_journal":
        kinds = data.get("kinds")
        if kinds is not None and (
            not isinstance(kinds, list) or any(not isinstance(kind, str) for kind in kinds)
        ):
            raise DecisionError("query kinds must be a list of strings")
        query = {
            "kinds": kinds,
            "since": data.get("since"),
            "until": data.get("until"),
            "limit": data.get("limit", 200),
            "reason": str(data.get("reason", ""))[:500],
        }
        for field in ("since", "until"):
            if query[field] is not None and not isinstance(query[field], (int, float)):
                raise DecisionError(f"query {field} must be a number")
        if not isinstance(query["limit"], int) or query["limit"] < 1:
            raise DecisionError("query limit must be a positive integer")
        return AgentDecision(action="query_journal", query=query)

    if action == "inspect_skill":
        name = data.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{2,63}", name):
            raise DecisionError("inspect_skill requires a valid skill name")
        return AgentDecision(action="inspect_skill", skill_name=name)

    if action == "finish":
        return AgentDecision(action="finish", summary=str(data.get("summary", ""))[:2000])

    if action not in ("run_policy", "run_skill"):
        raise DecisionError(
            "action must be query_journal, inspect_skill, run_policy, run_skill or finish"
        )
    plan = data.get("plan", [])
    if not isinstance(plan, list) or any(not isinstance(step, str) for step in plan):
        raise DecisionError("plan must be a list of strings")
    params = data.get("params", {})
    if not isinstance(params, dict):
        raise DecisionError("params must be an object")
    timeout = data.get("timeout", DEFAULT_POLICY_TIMEOUT)
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout):
        raise DecisionError("timeout must be a finite number")
    timeout = min(MAX_POLICY_TIMEOUT, max(MIN_POLICY_TIMEOUT, float(timeout)))

    updates = []
    raw_updates = data.get("memory_updates", [])
    if not isinstance(raw_updates, list):
        raise DecisionError("memory_updates must be a list")
    for raw in raw_updates[:30]:
        if not isinstance(raw, dict):
            continue
        kind, memory_text = raw.get("kind"), raw.get("text")
        if isinstance(kind, str) and isinstance(memory_text, str):
            updates.append(MemoryUpdate(kind=kind, text=memory_text[:2000]))

    if action == "run_skill":
        name = data.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{2,63}", name):
            raise DecisionError("run_skill requires a valid skill name")
        return AgentDecision(
            action="run_skill",
            intent=str(data.get("intent", ""))[:1000],
            plan=tuple(step[:500] for step in plan[:20]),
            expectation=str(data.get("expectation", ""))[:1000],
            params=params,
            timeout=timeout,
            memory_updates=tuple(updates),
            skill_name=name,
        )

    policy = data.get("policy")
    if not isinstance(policy, str) or not policy.strip():
        raise DecisionError("run_policy requires non-empty policy source")
    if len(policy) > MAX_POLICY_SOURCE_CHARS:
        raise DecisionError("policy source exceeds the size limit")
    save_skill = None
    raw_skill = data.get("save_skill")
    if raw_skill is not None:
        if not isinstance(raw_skill, dict):
            raise DecisionError("save_skill must be an object")
        parameters = raw_skill.get("parameters", [])
        if not isinstance(parameters, list) or any(
            not isinstance(item, str) for item in parameters
        ):
            raise DecisionError("save_skill.parameters must be a list of strings")
        try:
            save_skill = validate_skill(
                SkillDraft(
                    name=str(raw_skill.get("name", "")),
                    description=str(raw_skill.get("description", "")),
                    parameters=tuple(parameters),
                    source=policy,
                )
            )
        except ValueError as exc:
            raise DecisionError(f"invalid save_skill: {exc}") from exc
    return AgentDecision(
        action="run_policy",
        intent=str(data.get("intent", ""))[:1000],
        plan=tuple(step[:500] for step in plan[:20]),
        expectation=str(data.get("expectation", ""))[:1000],
        policy=policy,
        params=params,
        timeout=timeout,
        memory_updates=tuple(updates),
        save_skill=save_skill,
    )


def _clip_text(value: object, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _compact_event(event: dict) -> dict:
    """Keep event metadata and small scalar fields without nested packet payloads."""
    kind = str(event.get("kind", ""))
    compact = {"t": event.get("t"), "kind": kind}
    if kind == "dialog":
        dialog = event.get("dialog")
        if isinstance(dialog, dict):
            for key in ("kind", "guid", "quest_id", "title"):
                value = dialog.get(key)
                if isinstance(value, str):
                    compact[f"dialog_{key}" if key == "kind" else key] = _clip_text(
                        value, COMPACT_EVENT_TEXT_CHARS
                    )
                elif value is not None and isinstance(value, (int, float, bool)):
                    compact[f"dialog_{key}" if key == "kind" else key] = value
            offers = dialog.get("quests") or dialog.get("quest_items") or []
            quest_ids = [
                offer.get("quest_id")
                for offer in offers[:10]
                if isinstance(offer, dict) and offer.get("quest_id") is not None
            ]
            if quest_ids:
                compact["quest_ids"] = quest_ids
        return compact
    if kind == "npc_text":
        compact["text_id"] = event.get("text_id")
        return compact

    for key, value in event.items():
        if key in ("t", "kind"):
            continue
        if value is None or isinstance(value, (int, float, bool)):
            compact[key] = value
        elif isinstance(value, str):
            compact[key] = _clip_text(value, COMPACT_EVENT_TEXT_CHARS)
        elif (
            isinstance(value, list)
            and len(value) <= 12
            and all(isinstance(item, (int, float, bool, str)) for item in value)
        ):
            compact[key] = [
                _clip_text(item, 80) if isinstance(item, str) else item for item in value
            ]
        elif isinstance(value, dict):
            flat = {
                nested_key: _clip_text(nested_value, 80)
                if isinstance(nested_value, str)
                else nested_value
                for nested_key, nested_value in list(value.items())[:8]
                if nested_value is None or isinstance(nested_value, (int, float, bool, str))
            }
            if flat and len(json.dumps(flat, ensure_ascii=False)) <= 300:
                compact[key] = flat
    return compact


def summarize_events(events: list[dict], *, limit: int = 40) -> dict:
    """Deterministically compress a journal interval while keeping /say verbatim."""
    counts = Counter(event["kind"] for event in events)
    chat = [
        event for event in events if event["kind"] == "chat" and event.get("chat_type") == "say"
    ]
    notable = [
        _compact_event(event)
        for event in events
        if event["kind"] not in NOISY_EVENT_KINDS and event["kind"] != "chat"
    ]
    omitted = max(0, len(notable) - limit)
    if len(notable) > limit:
        notable = notable[-limit:]
    failed = [
        event
        for event in events
        if event["kind"] in ("action_failed", "move_failed", "client_error", "unparsed")
    ][-50:]
    return {
        "event_count": len(events),
        "counts": dict(sorted(counts.items())),
        "say": chat,
        "failed_observations": failed,
        "notable_events": notable,
        "omitted_notable_events": omitted,
    }


def _policy_succeeded(report: dict) -> bool:
    if report.get("reason") != "finished" or report.get("failed_actions"):
        return False
    result = report.get("result")
    return not (isinstance(result, dict) and result.get("result") in ("failed", "no_path"))


def _skill_outcome_reason(report: dict) -> str:
    result = report.get("result")
    if isinstance(result, dict) and isinstance(result.get("reason"), str):
        return result["reason"]
    if report.get("reason") == "finished" and report.get("failed_actions"):
        return str(report["failed_actions"][-1].get("reason", "failed"))
    return str(report.get("reason", "unknown"))


def _canonical_policy_source(source: str) -> str:
    try:
        return ast.dump(ast.parse(source), include_attributes=False)
    except SyntaxError:
        return source


def policy_fingerprint(decision: AgentDecision, source: str) -> str:
    """Identify equivalent policy attempts without persisting raw parameters separately."""
    payload = {
        "params": decision.params or {},
        "source": _canonical_policy_source(source),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _episode_progress_changed(episode: dict) -> bool | None:
    report = episode.get("report")
    progress = report.get("progress") if isinstance(report, dict) else None
    changed = progress.get("changed") if isinstance(progress, dict) else None
    return changed if isinstance(changed, bool) else None


def analyze_stuck_episodes(
    episodes: list[dict],
    *,
    no_progress_runs: int = 4,
    repeated_policy_runs: int = 3,
    fallback_intent: str = "",
) -> dict:
    """Summarize ineffective policy loops from this agent's own episode history."""
    episodes = list(episodes)
    latest = episodes[-1] if episodes else {}
    latest_report = latest.get("report") if isinstance(latest.get("report"), dict) else {}

    consecutive_no_progress = 0
    for episode in reversed(episodes):
        if _episode_progress_changed(episode) is not False:
            break
        consecutive_no_progress += 1

    repetitions = 0
    latest_fingerprint = str(latest.get("policy_fingerprint") or "")
    if latest_fingerprint:
        for episode in reversed(episodes):
            if episode.get("policy_fingerprint") != latest_fingerprint:
                break
            if _episode_progress_changed(episode) is not False:
                break
            repetitions += 1

    repeated_policy = repetitions >= max(1, repeated_policy_runs)
    no_progress = consecutive_no_progress >= max(1, no_progress_runs)
    stuck = repeated_policy or no_progress
    last_progress = latest_report.get("progress")
    suggestions = []
    if stuck:
        if repeated_policy:
            suggestions.append(
                "Do not repeat this policy or intent; use save_skill or reuse only after changing "
                "the approach."
            )
        suggestions.append(
            "Re-read g.quest_log, g.quest_info and the objective text, then inspect "
            "visible_quest_givers and nearby observations for a concrete target."
        )
        suggestions.append(
            "If no yellow_exclamation quest giver is visible, explore roads or settlements; "
            "otherwise move to the objective target and perform the required interaction."
        )
        if isinstance(last_progress, dict) and last_progress.get("oscillation"):
            suggestions.append(
                "Your last movement returned to a recently visited location; choose a "
                "different destination or work on an accepted quest objective."
            )
        suggestions.append(
            "Verify the new policy by its report.progress changes: map, position, quest_log, xp "
            "or inventory."
        )

    return {
        "stuck": stuck,
        "consecutive_no_progress": consecutive_no_progress,
        "repeated_policy": repeated_policy,
        "policy_repetitions": repetitions,
        "last_intent": str(latest.get("intent") or fallback_intent)[:1000],
        "last_report": str(latest_report.get("reason", ""))[:64],
        "last_progress": last_progress if isinstance(last_progress, dict) else None,
        "suggestions": suggestions,
    }


_SPEAK_WITH = re.compile(
    r"\b(?:(?:speak with|talk to|return to)|deliver\s+[^.,;:]+?\s+to)\s+"
    r"([A-Z][A-Za-z' -]+?)(?=[.,;:]|$)",
    re.IGNORECASE,
)


def quest_target_summary(info: dict) -> dict:
    """Extract actionable targets only from quest data this client received."""
    text = str(info.get("objective_text", ""))
    objective_lines = [
        str(line).strip() for line in info.get("objective_texts", []) if str(line).strip()
    ]
    objectives = info.get("objectives", [])
    kill_targets = []
    item_targets = []
    for objective in objectives:
        if not isinstance(objective, dict):
            continue
        if objective.get("creature_id"):
            kill_targets.append(
                {
                    "creature_id": int(objective["creature_id"]),
                    "count": int(objective.get("kill_count") or 0),
                }
            )
        if objective.get("required_item_id"):
            item_targets.append(
                {
                    "item_id": int(objective["required_item_id"]),
                    "count": int(objective.get("required_item_count") or 0),
                }
            )
    speak_with = []
    for part in [text, *objective_lines]:
        if part:
            speak_with.extend(match.strip() for match in _SPEAK_WITH.findall(part))
    return {
        "objective_text": text,
        "objective_lines": objective_lines,
        "speak_with": list(dict.fromkeys(speak_with)),
        "kill_creature_ids": list(dict.fromkeys(item["creature_id"] for item in kill_targets)),
        "kill_targets": kill_targets,
        "required_item_ids": list(dict.fromkeys(item["item_id"] for item in item_targets)),
        "item_targets": item_targets,
    }


def is_quest_giver_candidate(observation: dict) -> bool:
    kind = observation.get("type")
    if kind == "creature":
        return bool(int(observation.get("npc_flags") or 0) & 2)
    if kind == "gameobject":
        return observation.get("gameobject_type") == 2
    return False


def _is_full_quest_info(info: object) -> bool:
    return (
        isinstance(info, dict)
        and "quest_method" in info
        and isinstance(info.get("objectives"), list)
        and "objective_text" in info
    )


def compact_quest_info(info: dict, *, detail_chars: int = 1_500) -> dict:
    """Keep the quest text needed to reason while dropping packet bookkeeping."""
    compact = {}
    for key in (
        "quest_id",
        "quest_level",
        "zone_or_sort",
        "title",
        "next_quest_in_chain",
        "money_reward",
        "reward_spell",
    ):
        if key in info:
            compact[key] = info[key]
    for key in ("details", "text"):
        if isinstance(info.get(key), str):
            compact[key] = _clip_text(info[key], detail_chars)
    for key in ("objective_text", "end_text"):
        if isinstance(info.get(key), str):
            compact[key] = _clip_text(info[key], 1_000)
    objectives = info.get("objectives")
    if isinstance(objectives, list):
        compact["objectives"] = [
            {
                key: objective.get(key, 0)
                for key in (
                    "creature_id",
                    "kill_count",
                    "required_item_id",
                    "required_item_count",
                )
            }
            for objective in objectives[:4]
            if isinstance(objective, dict)
        ]
    elif isinstance(objectives, str):
        compact["objectives"] = _clip_text(objectives, detail_chars)
    objective_texts = info.get("objective_texts")
    if isinstance(objective_texts, list):
        compact["objective_texts"] = [
            _clip_text(line, 300) for line in objective_texts[:4] if str(line).strip()
        ]
    if "position" in info:
        compact["position"] = info["position"]
    return compact


def compact_dialog(dialog: object) -> dict | None:
    if not isinstance(dialog, dict):
        return None
    compact = {}
    for key in (
        "kind",
        "guid",
        "quest_id",
        "title",
        "complete",
        "completable",
        "money_reward",
    ):
        if key in dialog:
            compact[key] = dialog[key]
    for key in ("text", "objectives"):
        if isinstance(dialog.get(key), str):
            compact[key] = _clip_text(dialog[key], 1_000)
    options = dialog.get("options")
    if isinstance(options, list):
        compact["options"] = [
            {
                key: _clip_text(option.get(key), 160)
                if isinstance(option.get(key), str)
                else option.get(key)
                for key in ("id", "icon", "coded", "message")
                if key in option
            }
            for option in options[:10]
            if isinstance(option, dict)
        ]
    quests = dialog.get("quests") or dialog.get("quest_items")
    if isinstance(quests, list):
        compact["quests"] = [
            {
                key: _clip_text(quest.get(key), 160)
                if isinstance(quest.get(key), str)
                else quest.get(key)
                for key in ("quest_id", "title", "level", "quest_icon")
                if key in quest
            }
            for quest in quests[:10]
            if isinstance(quest, dict)
        ]
    return compact


def compact_policy_report(report: dict | None) -> dict | None:
    if not isinstance(report, dict):
        return None
    result = report.get("result")
    if isinstance(result, str):
        compact_result = _clip_text(result, 500)
    elif result is not None:
        compact_result = _clip_text(
            json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str), 500
        )
    else:
        compact_result = None
    failures = []
    for failure in list(report.get("failed_actions") or [])[-3:]:
        if isinstance(failure, dict):
            failures.append(
                {
                    "action": _clip_text(failure.get("action", ""), 64),
                    "reason": _clip_text(failure.get("reason", ""), 160),
                }
            )
    return {
        "reason": _clip_text(report.get("reason", ""), 64),
        "detail": _clip_text(report.get("detail", ""), 240),
        "error": _clip_text(report.get("error") or "", 800) or None,
        "result": compact_result,
        "progress": report.get("progress"),
        "failed_actions": failures,
        "logs": [_clip_text(line, 240) for line in list(report.get("logs") or [])[-2:]],
    }


def _compact_episode_observation(summary: object) -> dict | None:
    if not isinstance(summary, dict):
        return None
    counts = summary.get("counts")
    compact_counts = {
        str(kind): int(count)
        for kind, count in list((counts or {}).items())[:20]
        if isinstance(count, (int, float))
    }
    return {
        "event_count": int(summary.get("event_count") or 0),
        "counts": compact_counts,
        "say_count": len(summary.get("say") or []),
        "notable_event_count": len(summary.get("notable_events") or []),
    }


def active_quest_summaries(client_state: dict) -> list[dict]:
    quest_log = client_state.get("quest_log") or {}
    targets = client_state.get("quest_targets") or {}
    quests = client_state.get("quests") or {}
    active = []
    for raw_quest_id, status in quest_log.items():
        quest_id = int(raw_quest_id)
        target = targets.get(quest_id) or targets.get(str(quest_id)) or {}
        info = quests.get(quest_id) or quests.get(str(quest_id)) or {}
        active.append(
            {
                "quest_id": quest_id,
                "title": _clip_text(info.get("title", ""), 160),
                "objective_text": _clip_text(
                    target.get("objective_text") or info.get("objective_text") or "", 300
                ),
                "complete": bool(status.get("complete")),
                "speak_with": target.get("speak_with", [])[:5],
                "kill_targets": target.get("kill_targets", [])[:4],
                "item_targets": target.get("item_targets", [])[:4],
            }
        )
    return active


class _AttentionWatcher:
    def __init__(
        self,
        client: HeadlessClient,
        limits: AgentLimits,
        *,
        attack_wake_allowed: Callable[[], bool],
    ) -> None:
        self.client = client
        self.limits = limits
        self._attack_wake_allowed = attack_wake_allowed
        self._event = asyncio.Event()
        self.reason = ""
        self._unsubscribe = client.journal.subscribe(self._observe)
        if client.closed.is_set():
            self._wake("connection closed")

    def _wake(self, reason: str) -> None:
        if not self._event.is_set():
            self.reason = reason
            self._event.set()

    def _observe(self, event: dict) -> None:
        kind = event["kind"]
        if kind == "chat":
            if self.limits.wake_on_say and event.get("chat_type") == "say":
                self._wake("a /say was heard nearby")
            return
        if kind == "mail_arrived" and self.limits.wake_on_mail:
            self._wake("mail arrived")
            return
        if kind == "party_invite" and self.limits.wake_on_party_invite:
            self._wake("a nearby player invited this character")
            return
        if kind == "disconnected":
            self._wake("the game server disconnected")
            return
        own = f"0x{self.client.guid:016X}" if self.client.guid is not None else None
        if (
            self.limits.wake_on_attack
            and self._attack_wake_allowed()
            and self.client.attacking is None
            and kind in ("attack_started", "melee")
        ):
            target = event.get("target")
            if target == own:
                self._wake("this character was attacked")
            elif any(
                member.get("visible")
                and member.get("distance", math.inf) <= 25
                and member.get("guid") == target
                for member in self.client.party["members"]
            ):
                self._wake("a nearby party member was attacked")
        elif self.limits.wake_on_low_health and kind == "unit_changed" and event.get("guid") == own:
            health, maximum = event.get("health"), event.get("max_health")
            if health == 0:
                self._wake("this character died")
            elif maximum and health / maximum < self.limits.health_attention_ratio:
                self._wake("this character's health fell below the attention threshold")

    def wait(self) -> asyncio.Future:
        return asyncio.create_task(self._event.wait())

    def close(self) -> None:
        self._unsubscribe()


class AgentRunner:
    """Ask a model for policies, run them, and feed their effects back to the model."""

    def __init__(
        self,
        client: HeadlessClient,
        backend: ModelBackend,
        memory: AgentMemory,
        *,
        goal: str,
        limits: AgentLimits | None = None,
    ) -> None:
        if not goal.strip():
            raise ValueError("an agent goal is required")
        self.client = client
        self.api = GameAPI(client)
        self.backend = backend
        self.memory = memory
        self.goal = goal
        self.limits = limits or AgentLimits()
        self.memory.ensure_goal(goal)
        self.last_report: dict | None = None
        self._attack_wake_ready_at = 0.0
        self._set_activity("starting")

    def _set_activity(self, phase: str, *, decision: AgentDecision | None = None) -> None:
        self.client.agent_status = build_activity(
            self.client,
            goal=self.memory.goal,
            turn=self.memory.turn,
            strategy=self.memory.strategy,
            phase=phase,
            last_report=self.last_report,
            decision=decision,
        )

    async def _discover_quest_givers(self, nearby: list[dict]) -> dict[str, dict]:
        """Refresh quest markers through this client's normal server query."""
        if self.client.conn is None or self.client.closed.is_set():
            return {}
        candidates = [unit for unit in nearby if is_quest_giver_candidate(unit)]
        discovered = {}
        for candidate in candidates[: max(0, self.limits.max_quest_giver_queries)]:
            result = await self.api.quest_status(candidate)
            if not isinstance(result, dict) or result.get("result") != "read":
                continue
            status = result.get("status")
            marker = result.get("marker")
            if isinstance(status, str):
                discovered[candidate["guid"]] = {
                    "quest_status": status,
                    "quest_marker": marker if isinstance(marker, str) else "none",
                }
        return discovered

    async def _client_state(self) -> dict:
        me = self.api.me
        if me is None:
            # A map/instance transition clears the old object set and rebuilds it
            # after SMSG_NEW_WORLD. Do not turn that short server-driven gap into
            # an agent crash; wait for this client's own object to return.
            if not await self.client.wait_until(lambda: self.api.me is not None, timeout=10):
                raise RuntimeError("the client has no character in the world")
            me = self.api.me
            if me is None:
                raise RuntimeError("the client has no character in the world")
        compact_fields = (
            "guid",
            "type",
            "name",
            "entry",
            "position",
            "distance",
            "level",
            "health",
            "max_health",
            "npc_flags",
            "gameobject_type",
            "quest_status",
            "quest_marker",
        )
        nearby_all = self.api.nearby(40)[:60]
        statuses = await self._discover_quest_givers(nearby_all)
        for unit in nearby_all:
            if unit.get("guid") in statuses:
                unit.update(statuses[unit["guid"]])
        selected_nearby = nearby_all[: self.limits.nearby_context]
        selected_guids = {unit.get("guid") for unit in selected_nearby}
        for unit in nearby_all[self.limits.nearby_context :]:
            if is_quest_giver_candidate(unit) and unit.get("guid") not in selected_guids:
                selected_nearby.append(unit)
        nearby = [
            {key: value for key, value in unit.items() if key in compact_fields}
            for unit in selected_nearby
        ]
        quest_givers = [
            {
                key: unit[key]
                for key in (
                    "guid",
                    "type",
                    "entry",
                    "name",
                    "position",
                    "distance",
                    "level",
                    "gameobject_type",
                    "quest_status",
                    "quest_marker",
                )
                if key in unit
            }
            for unit in nearby
            if is_quest_giver_candidate(unit)
        ]
        quest_log = self.api.quest_log
        dialog = self.api.dialog
        current_offers = []
        if isinstance(dialog, dict):
            if (
                dialog.get("quest_id") is not None
                and dialog.get("kind") in ("quest_details", "offer_reward")
                and dialog["quest_id"] not in quest_log
            ):
                current_offers.append(dialog["quest_id"])
            for offer in dialog.get("quests", []):
                quest_id = offer.get("quest_id") if isinstance(offer, dict) else None
                if quest_id is not None and quest_id not in quest_log:
                    current_offers.append(quest_id)
        current_offers = list(dict.fromkeys(current_offers))

        all_quests = self.api.quests
        quests = {}
        quest_targets = {}
        for quest_id in quest_log:
            cached = all_quests.get(quest_id)
            if _is_full_quest_info(cached):
                info = {"result": "read", **cached}
            else:
                info = await self.api.quest_info(quest_id)
            if isinstance(cached, dict):
                quests[quest_id] = compact_quest_info(
                    cached, detail_chars=self.limits.quest_detail_chars
                )
            if isinstance(info, dict) and info.get("result") == "read":
                quests[quest_id] = compact_quest_info(
                    info, detail_chars=self.limits.quest_detail_chars
                )
                quest_targets[quest_id] = quest_target_summary(info)
        for quest_id in current_offers:
            info = all_quests.get(quest_id)
            if isinstance(info, dict):
                quests[quest_id] = compact_quest_info(
                    info, detail_chars=self.limits.quest_detail_chars
                )
        mails = sorted(
            self.api.mails.values(),
            key=lambda letter: letter.get("t", 0) if isinstance(letter, dict) else 0,
        )[-5:]
        return {
            "me": me,
            "nearby": nearby,
            "visible_quest_givers": quest_givers,
            "current_quest_offers": current_offers,
            "quests": quests,
            "quest_targets": quest_targets,
            "quest_log": quest_log,
            "inventory": self.api.inventory,
            "party": self.api.party,
            "raid_targets": self.api.raid_targets,
            "dialog": compact_dialog(dialog),
            "mails": mails,
        }

    async def _context(self) -> tuple[dict, float, float, dict]:
        client_state = await self._client_state()
        active_quests = active_quest_summaries(client_state)
        until = time.time()
        since = self.memory.journal_cursor or 0.0
        events = self.api.journal(since=since, until=until)
        summary = summarize_events(events, limit=self.limits.context_notable_events)
        episodes = self.memory.recent_episodes(self.limits.episode_context)
        recent_episodes = [
            {
                "turn": episode["turn"],
                "intent": _clip_text(episode.get("intent", ""), 200),
                "observation": _compact_episode_observation(episode.get("summary")),
                "report": compact_policy_report(episode.get("report")),
            }
            for episode in episodes
        ]
        stuck = analyze_stuck_episodes(
            episodes,
            no_progress_runs=self.limits.stuck_no_progress_runs,
            repeated_policy_runs=self.limits.stuck_repeated_policy_runs,
            fallback_intent=self.memory.strategy.get("intent", ""),
        )
        memories = []
        seen_memories = set()
        for item in reversed(self.memory.recent_memories(self.limits.memory_context * 3)):
            text = _clip_text(item.get("text", ""), self.limits.memory_chars)
            if not text or text in seen_memories:
                continue
            seen_memories.add(text)
            memories.append({**item, "text": text})
            if len(memories) >= self.limits.memory_context:
                break
        memories.reverse()
        skills = [
            {
                "name": skill.get("name", ""),
                "description": _clip_text(
                    skill.get("description", ""), self.limits.skill_description_chars
                ),
                "parameters": skill.get("parameters", []),
                "successes": skill.get("successes", 0),
                "failures": skill.get("failures", 0),
                "last_used": skill.get("last_used"),
                "last_reason": _clip_text(skill.get("last_reason") or "", 160),
            }
            for skill in self.memory.list_skills(self.limits.skill_context)
        ]
        context = {
            "goal": self.goal,
            "turn": self.memory.turn + 1,
            "character": self.client.character.name if self.client.character is not None else None,
            "active_quests": active_quests,
            "strategy": self.memory.strategy,
            "memories": memories,
            "skills": skills,
            "recent_episodes": recent_episodes,
            "stuck_analysis": stuck,
            "observations": {"since": since, "until": until, "summary": summary},
            "client_state": client_state,
            "last_policy_report": compact_policy_report(self.last_report),
            "previous_model_error": _clip_text(self.memory.last_model_error or "", 600) or None,
        }
        return context, since, until, summary

    def _query_journal(self, query: dict, since: float, until: float) -> dict:
        requested_since = query.get("since")
        requested_until = query.get("until")
        query_since = max(since, float(requested_since)) if requested_since is not None else since
        query_until = min(until, float(requested_until)) if requested_until is not None else until
        query_until = max(query_since, query_until)
        kinds = query.get("kinds")
        events = self.api.journal(kinds=kinds, since=query_since, until=query_until)
        limit = min(query["limit"], self.limits.max_query_events)
        selected = events[-limit:]
        selected = [
            event if event.get("kind") in ("chat", "policy_log") else _compact_event(event)
            for event in selected
        ]
        return {
            "reason": query.get("reason", ""),
            "since": query_since,
            "until": query_until,
            "event_count": len(events),
            "omitted": len(events) - len(selected),
            "events": selected,
        }

    async def _model_exchange(self) -> _Exchange:
        context, since, until, summary = await self._context()
        system = system_prompt()
        stuck = context.get("stuck_analysis") or {}
        if stuck.get("stuck"):
            feedback = {
                "last_intent": stuck.get("last_intent", ""),
                "last_report": stuck.get("last_report", ""),
                "consecutive_no_progress": stuck.get("consecutive_no_progress", 0),
                "repeated_policy": stuck.get("repeated_policy", False),
                "suggestions": stuck.get("suggestions", []),
            }
            system += (
                "\n\nCURRENT HOST FEEDBACK:\n"
                + json.dumps(feedback, ensure_ascii=False)
                + "\nDo not choose the same policy or intent. Re-read the current quest objective "
                "and choose a different observed target or exploration move."
            )
        active = context.get("active_quests") or []
        if active:
            lines = [
                "\n\nACTIVE QUEST PRIORITY:",
                "You already have accepted quests. Work on these objectives before searching "
                "for yellow_exclamation quest givers or accepting more work:",
            ]
            for quest in active[:10]:
                line = f"- Quest {quest['quest_id']} "
                if quest.get("title"):
                    line += f"{quest['title']}: "
                line += quest.get("objective_text") or "Read g.quest_info for the objective."
                if quest.get("complete"):
                    line += " [objectives complete; turn in]"
                if quest.get("speak_with"):
                    line += f" Speak with: {', '.join(quest['speak_with'])}."
                if quest.get("kill_targets"):
                    ids = ", ".join(
                        f"{target['creature_id']} x{target['count']}"
                        for target in quest["kill_targets"]
                    )
                    line += f" Kill creature entries: {ids}."
                if quest.get("item_targets"):
                    ids = ", ".join(
                        f"{target['item_id']} x{target['count']}"
                        for target in quest["item_targets"]
                    )
                    line += f" Required item entries: {ids}."
                lines.append(line)
            system += "\n".join(lines)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
        ]
        for _ in range(self.limits.max_queries_per_call + 1):
            reply = await self.backend.complete(messages)
            if reply.finish_reason == "length":
                raise DecisionError(
                    "model reply hit the output token limit. Return a shorter JSON object and "
                    "a simpler policy with every bracket and quote closed.",
                    journal_until=until,
                )
            try:
                decision = parse_decision(reply.content)
            except DecisionError as exc:
                raise DecisionError(
                    _clip_text(f"{exc}; raw reply: {reply.content}", 900),
                    journal_until=until,
                ) from exc
            if decision.action not in ("query_journal", "inspect_skill"):
                return _Exchange(
                    since,
                    until,
                    summary,
                    decision,
                    context.get("stuck_analysis") or {},
                )
            if decision.action == "query_journal":
                tool_name = "journal_query"
                result = self._query_journal(decision.query, since, until)
            else:
                tool_name = "skill_inspection"
                skill = self.memory.get_skill(decision.skill_name)
                if skill is None:
                    result = {"found": False, "name": decision.skill_name}
                else:
                    source = str(skill.get("source", ""))
                    result = {
                        "found": True,
                        **skill,
                        "source": _clip_text(source, self.limits.max_inspect_skill_chars),
                    }
                    if len(source) > self.limits.max_inspect_skill_chars:
                        result["source_truncated"] = True
            messages.extend(
                [
                    {"role": "assistant", "content": reply.content},
                    {"role": "user", "content": json.dumps({tool_name: result})},
                ]
            )
        raise DecisionError(
            "model exceeded the tool-query limit without choosing a policy",
            journal_until=until,
        )

    def _progress_snapshot(self) -> dict:
        """Capture client-observed state that counts as meaningful game progress."""
        me = self.api.me or {}
        position = self.client.position
        quest_log = []
        for quest_id, quest in sorted(self.api.quest_log.items()):
            quest_log.append(
                (
                    int(quest_id),
                    bool(quest.get("complete")),
                    bool(quest.get("failed")),
                    tuple(int(count) for count in quest.get("counts") or ()),
                )
            )
        inventory = sorted(
            (item.get("guid"), item.get("entry"), item.get("type"), item.get("count"))
            for item in self.api.inventory
            if isinstance(item, dict)
        )
        return {
            "map": self.client.map_id,
            "position": ((position.x, position.y, position.z) if position is not None else None),
            "quest_log": tuple(quest_log),
            "xp": int(me.get("xp") or 0),
            "level": int(me.get("level") or 0),
            "inventory": tuple(inventory),
            "journal_marker": self.client.journal.events[-1]
            if self.client.journal.events
            else None,
        }

    def _events_after_marker(self, marker: dict | None) -> list[dict]:
        events = list(self.client.journal.events)
        if marker is None:
            return events
        for index in range(len(events) - 1, -1, -1):
            if events[index] is marker:
                return events[index + 1 :]
        return events

    def _recent_progress_positions(self) -> list[tuple[object, tuple[float, float, float]]]:
        positions = []
        for episode in self.memory.recent_episodes(self.limits.oscillation_history):
            report = episode.get("report")
            progress = report.get("progress") if isinstance(report, dict) else None
            if not isinstance(progress, dict):
                continue
            map_id = progress.get("end_map")
            position = progress.get("end_position")
            if (
                map_id is not None
                and isinstance(position, list)
                and len(position) == 3
                and all(isinstance(value, (int, float)) for value in position)
            ):
                positions.append((map_id, tuple(float(value) for value in position)))
        return positions

    def _progress_delta(self, before: dict, after: dict) -> dict:
        changes = []
        moved_yards = 0.0
        oscillation = False
        if before["map"] != after["map"]:
            changes.append("map")
        elif before["position"] is not None and after["position"] is not None:
            moved_yards = math.dist(before["position"], after["position"])
            if moved_yards >= self.limits.progress_move_yards:
                changes.append("position")
                recent = self._recent_progress_positions()
                older = recent[:-1]
                if any(
                    map_id == after["map"]
                    and math.dist(position, after["position"])
                    <= self.limits.oscillation_radius_yards
                    for map_id, position in older
                ):
                    changes.remove("position")
                    oscillation = True
        if before["quest_log"] != after["quest_log"]:
            changes.append("quest_log")
        if before["xp"] != after["xp"] or before["level"] != after["level"]:
            changes.append("xp")
        if before["inventory"] != after["inventory"]:
            changes.append("inventory")
        observed = self._events_after_marker(before["journal_marker"])
        event_kinds = {event.get("kind") for event in observed}
        quest_progress = bool(
            event_kinds
            & {"quest_log", "quest_accepted", "quest_complete", "quest_kill", "quest_item"}
        )
        rewarded_xp = any(
            event.get("kind") == "quest_rewarded" and int(event.get("experience_reward") or 0) > 0
            for event in observed
        )
        if (quest_progress or event_kinds & {"quest_rewarded"}) and "quest_log" not in changes:
            changes.append("quest_log")
        if ("xp_gained" in event_kinds or rewarded_xp) and "xp" not in changes:
            changes.append("xp")
        if "item_changed" in event_kinds and "inventory" not in changes:
            changes.append("inventory")
        return {
            "changed": bool(changes),
            "changes": changes,
            "moved_yards": round(moved_yards, 2),
            "oscillation": oscillation,
            "end_map": after["map"],
            "end_position": (
                [round(value, 2) for value in after["position"]]
                if after["position"] is not None
                else None
            ),
        }

    async def _settle_after_policy(self) -> None:
        """Wait briefly for ordered world updates before judging progress."""
        conn = self.client.conn
        if (
            conn is None
            or self.client.closed.is_set()
            or self.client.guid is None
            or not hasattr(conn, "send")
        ):
            return
        with contextlib.suppress(ClientError, ConnectionError, TimeoutError):
            await self.client.sync(timeout=2.0)

    async def _run_policy(self, decision: AgentDecision, *, source: str | None = None) -> dict:
        watcher = _AttentionWatcher(
            self.client,
            self.limits,
            attack_wake_allowed=lambda: time.monotonic() >= self._attack_wake_ready_at,
        )
        try:
            run = await start_policy(
                self.api,
                source or decision.policy,
                params=decision.params or {},
                limits=Limits(timeout=decision.timeout),
            )
            report_task = asyncio.create_task(run.wait())
            wake_task = watcher.wait()
            done, _ = await asyncio.wait(
                {report_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if report_task in done:
                report = report_task.result()
            else:
                if watcher.reason in (
                    "this character was attacked",
                    "a nearby party member was attacked",
                ):
                    self._attack_wake_ready_at = time.monotonic() + self.limits.attack_wake_cooldown
                run.interrupt(watcher.reason)
                report = await report_task
            wake_task.cancel()
            await asyncio.gather(wake_task, return_exceptions=True)
            return report.as_dict()
        finally:
            watcher.close()

    async def _resume_game_server(self) -> bool:
        if not self.client.closed.is_set():
            return True
        if not self.limits.resume_game_server:
            return False
        paused = False
        retry = self.limits.reconnect_retry_initial
        while self.client.closed.is_set():
            if not paused:
                self.client.journal.record(
                    "agent_paused",
                    reason="the game connection is unavailable",
                    source="game",
                )
                paused = True
            try:
                await self.client.reconnect()
            except ClientError as exc:
                self.client.journal.record("agent_reconnect_failed", error=str(exc))
                await asyncio.sleep(retry)
                retry = min(retry * 2, self.limits.reconnect_retry_max)
                continue
            self.client.journal.record("agent_resumed", source="game")
            return True
        return True

    async def run(
        self,
        *,
        max_model_calls: int | None = None,
        stop_when: Callable[[], bool] | None = None,
    ) -> AgentResult:
        calls = 0
        policy_runs = 0
        retry = self.limits.inference_retry_initial
        paused = False
        while max_model_calls is None or calls < max_model_calls:
            if self.client.closed.is_set():
                self._set_activity("paused_game")
            if not await self._resume_game_server():
                self._set_activity("stopped")
                return AgentResult(
                    reason="game_unavailable",
                    model_calls=calls,
                    policy_runs=policy_runs,
                    last_report=self.last_report,
                    strategy=self.memory.strategy,
                )
            if stop_when is not None and stop_when():
                self._set_activity("stopped")
                return AgentResult(
                    reason="stop_condition",
                    model_calls=calls,
                    policy_runs=policy_runs,
                    last_report=self.last_report,
                    strategy=self.memory.strategy,
                )
            self._set_activity("thinking")
            try:
                exchange = await self._model_exchange()
            except InferenceUnavailable as exc:
                if not paused:
                    self.client.journal.record("agent_paused", reason=str(exc), source="inference")
                    paused = True
                self._set_activity("paused_inference")
                await asyncio.sleep(retry)
                retry = min(retry * 2, self.limits.inference_retry_max)
                continue
            except InferenceError as exc:
                self._set_activity("stopped")
                return AgentResult(
                    reason="inference_error",
                    model_calls=calls,
                    policy_runs=policy_runs,
                    last_report=self.last_report,
                    strategy={**self.memory.strategy, "error": str(exc)},
                )
            except DecisionError as exc:
                calls += 1
                self.memory.set_model_error(_clip_text(str(exc), 900))
                if exc.journal_until is not None:
                    self.memory.advance_journal_cursor(exc.journal_until)
                self.client.journal.record("model_reply_rejected", reason=_clip_text(str(exc), 240))
                continue

            calls += 1
            retry = self.limits.inference_retry_initial
            if paused:
                self.client.journal.record("agent_resumed", source="inference")
                paused = False
            decision = exchange.decision
            if decision.action == "finish":
                self._set_activity("finished", decision=decision)
                return AgentResult(
                    reason="model_finished",
                    model_calls=calls,
                    policy_runs=policy_runs,
                    last_report=self.last_report,
                    strategy=self.memory.strategy,
                )

            skill = None
            executed_source = None
            if decision.action == "run_skill":
                skill = self.memory.get_skill(decision.skill_name)
                if skill is None:
                    error = f"skill not found: {decision.skill_name}"
                    self.memory.set_model_error(error)
                    self.client.journal.record(
                        "skill_rejected", name=decision.skill_name, reason=error
                    )
                    self.memory.advance_journal_cursor(exchange.until)
                    continue
                expected = set(skill["parameters"])
                supplied = set((decision.params or {}).keys())
                if supplied != expected:
                    error = (
                        f"skill {decision.skill_name} parameters are {sorted(expected)}, "
                        f"but received {sorted(supplied)}"
                    )
                    self.memory.set_model_error(error)
                    self.client.journal.record(
                        "skill_rejected", name=decision.skill_name, reason=error
                    )
                    self.memory.advance_journal_cursor(exchange.until)
                    continue
                executed_source = skill["source"]

            policy_source = executed_source or decision.policy
            fingerprint = policy_fingerprint(decision, policy_source)
            latest_episodes = self.memory.recent_episodes(1)
            latest_fingerprint = (
                latest_episodes[-1].get("policy_fingerprint", "") if latest_episodes else ""
            )
            if (
                exchange.stuck_analysis.get("stuck")
                and latest_fingerprint
                and fingerprint == latest_fingerprint
            ):
                error = (
                    "stuck_analysis rejected a repeated no-progress policy. Do not repeat the "
                    "same source or skill parameters. Inspect g.quest_log, "
                    "g.quest_info and visible_quest_givers, then choose a different action."
                )
                self.memory.set_model_error(error)
                self.client.journal.record(
                    "policy_stuck_rejected",
                    intent=decision.intent,
                    policy_fingerprint=fingerprint,
                )
                self.memory.advance_journal_cursor(exchange.until)
                continue
            turn = self.memory.save_strategy(
                intent=decision.intent,
                plan=list(decision.plan),
                expectation=decision.expectation,
                cursor=exchange.until,
            )
            self.memory.add_memories(list(decision.memory_updates))
            self._set_activity("running_policy", decision=decision)
            before = self._progress_snapshot()
            report = await self._run_policy(decision, source=executed_source)
            await self._settle_after_policy()
            report["progress"] = self._progress_delta(before, self._progress_snapshot())
            succeeded = _policy_succeeded(report)
            self.memory.record_episode(
                summary=exchange.summary,
                report=report,
                policy=policy_source,
                policy_fingerprint=fingerprint,
                intent=decision.intent,
            )
            if skill is not None:
                reason = _skill_outcome_reason(report)
                self.memory.record_skill_result(skill["name"], reason=reason, success=succeeded)
                self.client.journal.record(
                    "skill_used",
                    name=skill["name"],
                    success=succeeded,
                    policy_reason=report["reason"],
                )
            if decision.save_skill is not None:
                if succeeded:
                    self.memory.save_skill(decision.save_skill)
                    self.memory.record_skill_result(
                        decision.save_skill.name,
                        reason="saved after successful policy",
                        success=True,
                    )
                    self.client.journal.record("skill_saved", name=decision.save_skill.name)
                else:
                    self.client.journal.record(
                        "skill_save_skipped",
                        name=decision.save_skill.name,
                        reason=_skill_outcome_reason(report),
                    )
            self.last_report = report
            policy_runs += 1
            self.client.journal.record(
                "agent_turn",
                turn=turn,
                intent=decision.intent,
                policy_reason=report["reason"],
                skill=skill["name"] if skill is not None else None,
                progress_changed=report["progress"]["changed"],
                progress_changes=report["progress"]["changes"],
            )
            self._set_activity("thinking", decision=decision)

        strategy = dict(self.memory.strategy)
        if self.memory.last_model_error:
            strategy["error"] = self.memory.last_model_error
        self._set_activity("stopped")
        return AgentResult(
            reason="max_model_calls",
            model_calls=calls,
            policy_runs=policy_runs,
            last_report=self.last_report,
            strategy=strategy,
        )
