"""The model/policy loop for one player (REQUIREMENTS.md R3-R13, R25-R27)."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
import hashlib
import inspect
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace

from wowswarm.agent.activity import build_activity
from wowswarm.agent.backend import InferenceError, InferenceUnavailable, ModelBackend, ModelReply
from wowswarm.agent.map_views import build_map_view, world_map_url, zone_map_url
from wowswarm.agent.memory import AgentMemory, MemoryUpdate, SkillDraft, validate_skill
from wowswarm.agent.minimap import discovery_names, minimap_url
from wowswarm.agent.quest_guidance import quest_guidance
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.journal import Journal
from wowswarm.client.quests import quest_target_summary
from wowswarm.client.spells import describe_spells
from wowswarm.policy import GameAPI, Limits, start_policy
from wowswarm.policy.api import METHODS, SNAPSHOTS

DEFAULT_POLICY_TIMEOUT = 90.0
MIN_POLICY_TIMEOUT = 30.0
MAX_POLICY_TIMEOUT = 120.0
MAX_POLICY_SOURCE_CHARS = 100_000
COMPACT_EVENT_TEXT_CHARS = 160
DEFAULT_MODEL_INPUT_TOKENS = 28_000
# These ratios are conservative for Qwen's tokenizer on this prompt shape:
# English instructions tokenize near 4.2 chars/token, while compact JSON and
# embedded Python tokenize near 2 chars/token.
PROMPT_PROSE_CHARS_PER_TOKEN = 4.2
PROMPT_DYNAMIC_CHARS_PER_TOKEN = 2.5
PROMPT_STRUCTURED_CHARS_PER_TOKEN = 2.0
CONTINUABLE_POLICY_RESULTS = frozenset(
    {
        "partial",
        "searched_waypoint",
        "searched",
        "explored",
        "target_not_observed",
        "no_visible_target",
        "no_kobolds_found",
        "moved",
    }
)
NON_REPEATABLE_POLICY_ACTIONS = frozenset(
    {
        "accept_invite",
        "accept_quest",
        "abandon_quest",
        "choose_reward",
        "complete_quest",
        "corpse_query",
        "decline_invite",
        "delete_mail",
        "destroy_item",
        "invite",
        "mailbox",
        "read_mail",
        "reclaim_corpse",
        "release_spirit",
        "repair_item",
        "repair_items",
        "request_reward",
        "return_mail",
        "say",
        "select_gossip",
        "send_mail",
        "sell_item",
        "spirit_heal",
        "take_mail_item",
        "take_mail_money",
        "talk_to",
        "use_item",
    }
)
ALLOWED_POLICY_MODULES = frozenset(
    {
        "bisect",
        "collections",
        "functools",
        "heapq",
        "itertools",
        "json",
        "math",
        "random",
        "re",
        "statistics",
    }
)

NOISY_EVENT_KINDS = frozenset(
    [
        "appeared",
        "disappeared",
        "unit_changed",
        "move_started",
        "move_heartbeat",
        "move_finished",
        "move_sample",
        "melee",
        "spell_damage",
        "visibility_refresh",
        "visibility_refresh_failed",
    ]
)

GENERIC_MEMORY_TEXTS = frozenset(
    {
        "durable lesson",
        "short durable lesson",
        "short durable lesson supported by observations",
        "specific fact proved by this turn",
    }
)

WORK_PLAN_PHASES = frozenset(
    {"travel", "quest", "grind", "turn_in", "gear", "profession", "reassess", "recovery"}
)
WORK_PLAN_STEP_STATUSES = frozenset({"pending", "active", "done", "blocked"})
WORK_PLAN_PHASE_ALIASES = {
    "questing": "quest",
    "grinding": "grind",
    "traveling": "travel",
    "turnin": "turn_in",
    "turn-in": "turn_in",
    "planning": "reassess",
    "inventory": "gear",
    "professions": "profession",
}
WORK_PLAN_STATUS_ALIASES = {
    "complete": "done",
    "completed": "done",
    "in_progress": "active",
    "in-progress": "active",
    "todo": "pending",
    "to_do": "pending",
}
MAX_WORK_PLAN_STEPS = 8
DEATH_LOOP_HISTORY_EPISODES = 12


def _memory_text_is_placeholder(text: str) -> bool:
    return text.strip().rstrip(".").casefold() in GENERIC_MEMORY_TEXTS


def parse_work_plan(value: object, *, existing: dict | None = None) -> dict | None:
    """Validate a partial durable-plan update and merge it with the current plan."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise DecisionError("work_plan must be an object")
    if not value:
        return None
    merged = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    recognized = False

    if "phase" in value:
        phase = value["phase"]
        if not isinstance(phase, str):
            raise DecisionError(
                f"work_plan.phase must be one of {', '.join(sorted(WORK_PLAN_PHASES))}"
            )
        normalized_phase = WORK_PLAN_PHASE_ALIASES.get(
            phase.strip().lower(), phase.strip().lower()
        )
        if normalized_phase not in WORK_PLAN_PHASES:
            raise DecisionError(
                f"work_plan.phase must be one of {', '.join(sorted(WORK_PLAN_PHASES))}"
            )
        merged["phase"] = normalized_phase
        recognized = True
    else:
        merged.setdefault("phase", "quest")

    for field, limit in (("objective", 400), ("done_when", 300), ("fallback", 400)):
        if field in value:
            text = value[field]
            if not isinstance(text, str):
                raise DecisionError(f"work_plan.{field} must be a string")
            merged[field] = text.strip()[:limit]
            recognized = True

    if "assumptions" in value:
        assumptions = value["assumptions"]
        if not isinstance(assumptions, list) or any(
            not isinstance(item, str) for item in assumptions
        ):
            raise DecisionError("work_plan.assumptions must be a list of strings")
        merged["assumptions"] = [item.strip()[:200] for item in assumptions[:5] if item.strip()]
        recognized = True

    if "steps" in value:
        raw_steps = value["steps"]
        if not isinstance(raw_steps, list) or len(raw_steps) > MAX_WORK_PLAN_STEPS:
            raise DecisionError(
                f"work_plan.steps must be a list of at most {MAX_WORK_PLAN_STEPS} steps"
            )
        previous_steps = existing.get("steps") if isinstance(existing, dict) else []
        previous_steps = previous_steps if isinstance(previous_steps, list) else []
        steps = []
        for index, raw_step in enumerate(raw_steps):
            previous_status = "pending"
            if index < len(previous_steps) and isinstance(previous_steps[index], dict):
                previous_status = previous_steps[index].get("status", "pending")
            if isinstance(raw_step, str):
                text = raw_step.strip()
                previous_text = (
                    previous_steps[index].get("text")
                    if index < len(previous_steps) and isinstance(previous_steps[index], dict)
                    else None
                )
                same_step = previous_text == text[:300]
                step = {
                    "text": text[:300],
                    "done_when": "",
                    "status": previous_status if same_step else "pending",
                }
            elif isinstance(raw_step, dict):
                text = raw_step.get("text")
                done_when = raw_step.get("done_when", "")
                previous_text = (
                    previous_steps[index].get("text")
                    if index < len(previous_steps) and isinstance(previous_steps[index], dict)
                    else None
                )
                default_status = previous_status if previous_text == text else "pending"
                status = raw_step.get("status", default_status)
                if not isinstance(text, str) or not text.strip():
                    raise DecisionError("each work_plan step needs non-empty text")
                if not isinstance(done_when, str):
                    raise DecisionError("work_plan step done_when must be a string")
                if isinstance(status, str):
                    status = WORK_PLAN_STATUS_ALIASES.get(
                        status.strip().lower(), status.strip().lower()
                    )
                if not isinstance(status, str) or status not in WORK_PLAN_STEP_STATUSES:
                    raise DecisionError(
                        f"work_plan step status must be one of "
                        f"{', '.join(sorted(WORK_PLAN_STEP_STATUSES))}"
                    )
                step = {
                    "text": text.strip()[:300],
                    "done_when": done_when.strip()[:300],
                    "status": status,
                }
            else:
                raise DecisionError("work_plan steps must be strings or objects")
            steps.append(step)
        merged["steps"] = steps
        recognized = True

    if "current_step" in value:
        current_step = value["current_step"]
        if type(current_step) is not int or current_step < 0:
            raise DecisionError("work_plan.current_step must be a nonnegative integer")
        merged["current_step"] = current_step
        recognized = True
    else:
        merged.setdefault("current_step", 0)

    steps = merged.get("steps")
    if isinstance(steps, list) and steps:
        merged["current_step"] = min(
            max(0, int(merged.get("current_step") or 0)), len(steps) - 1
        )
    else:
        merged["current_step"] = 0

    if not recognized:
        raise DecisionError("work_plan update must contain at least one supported field")
    return merged


def _work_plan_focus(plan: dict | None) -> dict | None:
    if not isinstance(plan, dict):
        return None
    steps = plan.get("steps") if isinstance(plan.get("steps"), list) else []
    current_step = plan.get("current_step")
    current_step = current_step if type(current_step) is int else 0
    current = (
        steps[current_step]
        if 0 <= current_step < len(steps) and isinstance(steps[current_step], dict)
        else {}
    )
    return {
        "phase": plan.get("phase", ""),
        "objective": _clip_text(plan.get("objective", ""), 240),
        "done_when": _clip_text(plan.get("done_when", ""), 200),
        "current_step": current_step,
        "step_text": _clip_text(current.get("text", ""), 240),
        "step_done_when": _clip_text(current.get("done_when", ""), 200),
        "fallback": _clip_text(plan.get("fallback", ""), 240),
        "step_statuses": [
            str(step.get("status", ""))
            for step in steps[:MAX_WORK_PLAN_STEPS]
            if isinstance(step, dict)
        ],
    }


def _observed_route_hint(situation: dict, *, min_yards: float = 20.0) -> dict | None:
    """Return the farthest recently walked waypoint as a client-observed search anchor."""
    candidates = []
    for waypoint in situation.get("recent_route_waypoints") or []:
        if not isinstance(waypoint, dict):
            continue
        position = waypoint.get("position")
        if not isinstance(position, dict) or not all(
            isinstance(position.get(axis), (int, float)) for axis in ("x", "y", "z")
        ):
            continue
        yards = float(waypoint.get("yards") or 0.0)
        if yards < min_yards:
            continue
        candidates.append(
            {
                "yards": round(yards, 1),
                "bearing": str(waypoint.get("bearing") or ""),
                "position": {
                    "x": round(float(position["x"]), 1),
                    "y": round(float(position["y"]), 1),
                    "z": round(float(position["z"]), 1),
                },
            }
        )
    if not candidates:
        return None
    return max(candidates, key=lambda waypoint: waypoint["yards"])


def _quest_npc_is_current_goal(quest: dict) -> bool:
    """Whether ``speak_with`` names an NPC to seek now rather than a later turn-in."""
    if quest.get("complete") is True:
        return True
    if not (quest.get("speak_with") or []):
        return False
    role = str(quest.get("speak_with_role") or "").strip().casefold()
    if role:
        return role == "objective"
    if quest.get("kill_targets"):
        return False
    text = str(quest.get("objective_text") or "").strip().casefold()
    if not text:
        return False
    if "then return" in text or "before returning" in text:
        return False
    item_targets = quest.get("item_targets") or []
    if item_targets and not text.startswith(("deliver ", "take ")):
        return False
    return text.startswith(
        (
            "seek ",
            "find ",
            "locate ",
            "look for ",
            "speak with ",
            "speak to ",
            "talk to ",
            "meet ",
            "deliver ",
            "take ",
            "report to ",
        )
    )


def _nearest_target_sighting(
    active_quests: list[dict], situation_quests: list[dict]
) -> dict | None:
    """Return the nearest prior location of an active target or required quest NPC."""
    by_id = {
        quest.get("quest_id"): quest
        for quest in situation_quests
        if isinstance(quest, dict) and quest.get("quest_id") is not None
    }
    candidates = []
    for quest in active_quests[:3]:
        if not isinstance(quest, dict):
            continue
        quest_id = quest.get("quest_id")
        complete = quest.get("complete") is True
        target_entries = set()
        if not complete:
            target_entries = {
                int(target["creature_id"])
                for target in (quest.get("kill_targets") or [])
                if isinstance(target, dict) and target.get("creature_id")
            }
            if not target_entries:
                target_entries = {
                    int(objective["creature_id"])
                    for objective in (quest.get("objective_progress") or [])
                    if isinstance(objective, dict) and objective.get("creature_id")
                }
        target_names = (
            {
                str(name).strip().casefold()
                for name in (quest.get("speak_with") or [])
                if str(name).strip()
            }
            if _quest_npc_is_current_goal(quest)
            else set()
        )
        if not target_entries and not target_names:
            continue
        situation_quest = by_id.get(quest_id) or {}
        if situation_quest.get("visible_matches"):
            continue
        for sighting in situation_quest.get("prior_sightings") or []:
            if not isinstance(sighting, dict):
                continue
            entry = sighting.get("entry")
            sighting_name = str(sighting.get("name") or "").strip().casefold()
            if target_entries and entry in target_entries and sighting_name not in target_names:
                purpose = "engage"
            elif target_names and sighting_name in target_names:
                purpose = "turn_in" if complete else "interact"
            else:
                continue
            position = sighting.get("position") or {}
            if not all(
                isinstance(position.get(axis), (int, float)) for axis in ("x", "y", "z")
            ):
                continue
            point = {
                "x": round(float(position["x"]), 1),
                "y": round(float(position["y"]), 1),
                "z": round(float(position["z"]), 1),
            }
            candidates.append(
                {
                    "quest_id": quest_id,
                    "name": sighting.get("name") or "",
                    "entry": entry,
                    **point,
                    "position": point,
                    "yards": sighting.get("yards"),
                    "bearing": sighting.get("bearing"),
                    "purpose": purpose,
                    "note": (
                        "client-observed prior location of an active quest target or required "
                        "NPC; move_to it and re-check g.nearest, since it may have moved"
                    ),
                }
            )
    if not candidates:
        return None
    return min(candidates, key=lambda item: float(item.get("yards") or 9999))


_COMPASS_HEADINGS = (
    "north",
    "northwest",
    "west",
    "southwest",
    "south",
    "southeast",
    "east",
    "northeast",
)
_NAMED_LANDMARK_PATTERN = re.compile(
    r"\b([A-Z][A-Za-z'\u2019-]*(?:\s+[A-Z][A-Za-z'\u2019-]*){0,3}\s+"
    r"(?:Mine|Cave|Camp|Ridge|Tower|Abbey|Lake|Pass|Tunnel|Den|Grove|Shore|Island|"
    r"Farm|Mill|Quarry|Outpost|Village|Settlement))\b"
)
_EXPLORE_HEADING_PATTERNS = (
    re.compile(
        r"g\.explore\(\s*['\"](northwest|northeast|southwest|southeast|north|south|east|west)['\"]",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bheading\s*(?:=|:)\s*['\"](northwest|northeast|southwest|southeast|north|south|east|west)['\"]",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bexplore(?:\s+(?:to|toward|along))?\s+"
        r"(northwest|northeast|southwest|southeast|north|south|east|west)\b",
        re.IGNORECASE,
    ),
)


def _named_landmarks(text: str) -> set[str]:
    """Return named places such as ``Fargodeep Mine`` without matching bare nouns."""
    if not isinstance(text, str):
        return set()
    names = set()
    for match in _NAMED_LANDMARK_PATTERN.finditer(text):
        name = re.sub(r"\s+", " ", match.group(1)).strip()
        name = re.sub(r"^(?:The|A|An)\s+", "", name)
        if name:
            names.add(name.casefold())
    return names


def _recent_explore_headings(episodes: list[dict], *, limit: int = 6) -> list[dict]:
    """Count compass headings the agent explicitly explored in recent policies."""
    counts: Counter[str] = Counter()
    last_seen: dict[str, int] = {}
    recent = episodes[-max(0, limit) :]
    for index, episode in enumerate(recent):
        if not isinstance(episode, dict):
            continue
        text = f"{episode.get('policy') or ''}\n{episode.get('intent') or ''}"
        episode_headings = set()
        for pattern in _EXPLORE_HEADING_PATTERNS:
            for match in pattern.finditer(text):
                episode_headings.add(match.group(1).lower())
        for heading in episode_headings:
            counts[heading] += 1
            last_seen[heading] = index
    return [
        {"heading": heading, "count": count}
        for heading, count in sorted(
            counts.items(), key=lambda item: (-item[1], -last_seen[item[0]])
        )
    ][:8]


def _heading_history_note(situation: dict) -> str:
    history = [
        item
        for item in (situation.get("recent_explore_headings") or [])
        if isinstance(item, dict)
        and item.get("heading")
        and int(item.get("count") or 0) >= 2
    ]
    if not history:
        return ""
    tried = [str(item["heading"]).lower() for item in history]
    parts = [
        f"{item['heading']} (x{int(item.get('count') or 1)})" for item in history[:4]
    ]
    alternatives = [heading for heading in _COMPASS_HEADINGS if heading not in tried]
    if alternatives:
        return (
            f" Recent explore policies repeated {', '.join(parts)} without progress; prefer a "
            f"different heading such as {', '.join(alternatives[:4])}, or keep a newly chosen "
            "heading for several turns until a discovery, target, or blocked path."
        )
    return (
        f" Recent explore policies repeated {', '.join(parts)}; try a different heading "
        "or move to an observed waypoint."
    )

SYSTEM_PROMPT = """You are one World of Warcraft 1.12.1 player. Use only observations received by
this client, never server/database/observer data or other characters' state.
Communicate only by /say and in-game mail.

Reply with exactly one JSON object and no prose, under 1,200 tokens.
The `decision_brief` object at the end of the user JSON summarizes the
highest-priority current-state constraints for this turn. Apply it before
choosing an action.

1. Query the journal for this model-call interval:
{
  "action": "query_journal",
  "kinds": ["chat", "quest_accepted"],
  "since": 0,
  "until": 0,
  "limit": 50,
  "reason": "why these events matter"
}
Omit kinds for all allowed events. Only nearby /say chat is available.

2. Inspect a saved skill or the last executed policy:
{"action": "inspect_skill", "name": "skill_name"}
{"action": "inspect_policy"}

The last policy is inspectable even if it failed or was never saved. Its source,
arguments, and observed outcome can guide a targeted revision:
{"action": "revise_policy", "turn": 12,
 "edits": [{"old": "exact old text", "new": "replacement text"}],
 "intent": "what the revision should achieve",
 "save_skill": {
   "name": "short_name",
   "description": "what it does",
   "parameters": ["arg"]
 }}
Each old string must occur exactly once. A revision keeps the last arguments
and timeout unless you supply replacements. save_skill is optional; include it
when this run proves a reusable procedure whose parameters match the function
arguments. If the next step requires a different action from the last policy
(for example, moving from quest acceptance to killing or travel), write a fresh
run_policy instead of forcing unrelated edits into the previous source.

3. Run a new policy:
{
  "action": "run_policy",
  "intent": "one concrete outcome",
  "plan": ["short step"],
  "expectation": "what the client should observe",
  "policy": "async def policy(g):\\n    ...",
  "params": {},
  "timeout": 90,
  "memory_updates": [],
  "save_skill": {
    "name": "short_name",
    "description": "what it does",
    "parameters": []
  }
}
save_skill is optional. Its parameters must exactly match the function args.
If save_skill is invalid, the policy still runs and the save request is skipped
with feedback; do not repeat a working policy only to repair optional metadata.
memory_updates is optional. Each item is
{"kind": "semantic|episodic|procedural|social", "text": "specific fact proved by this turn"}.
Never write generic placeholders such as "durable lesson". For quest-specific
facts, use the active quest id and the exact target names observed for that
quest; do not carry a completed quest's target names into a new quest.

4. Reuse a saved skill:
{
  "action": "run_skill",
  "name": "skill_name",
  "params": {"arg": "value"},
  "intent": "why now",
  "plan": ["use saved skill"],
  "expectation": "what should change",
  "timeout": 90,
  "memory_updates": []
}

Optionally include a durable plan update on run_policy, run_skill or revise_policy:
"work_plan": {
  "phase": "travel|quest|grind|turn_in|gear|profession|reassess|recovery",
  "objective": "the multi-step outcome you are working toward",
  "done_when": "client-observable condition for the whole objective",
  "steps": [{"text": "step", "done_when": "observable condition",
             "status": "pending|active|done|blocked"}],
  "current_step": 0,
  "fallback": "what to do when the current step is blocked",
  "assumptions": ["client-grounded assumption"]
}
A partial work_plan update is merged with the user JSON's `work_plan`. The short
`plan` field describes one policy; the user JSON's `work_plan` is the durable
plan across turns and is also readable inside a policy as `g.work_plan`.
Use it to advance, complete or revise the plan when observations justify it.

5. Finish only when client evidence proves the goal:
{"action": "finish", "summary": "client evidence that completes the goal"}

PRIORITY RULES
- If g.me["dead"] is true, death recovery is the only priority. Do not search for
  quests or attack until g.me["dead"] becomes false.
- Use the user JSON's `goal` to choose your next action. When questing supports it,
  `active_quests` shows accepted work. Decide whether to advance it, recover,
  fight, travel, or seek other opportunities based on the current observations.
  Choose target names, ids and targets from `client_state.quest_targets`,
  `client_state.quests` or `g.quest_info` and put them as policy literals.
- The `work_plan` in the user JSON, when present, is your durable multi-step plan. Execute its
  current step, preserve unchanged parts across turns, and update it through the
  optional "work_plan" field when a step completes, fails or observations
  contradict the plan. Use it for multi-turn outcomes such as reaching a
  settlement, finishing a quest chain, grinding a resource or reassessing gear
  and professions, not merely for one micro-action. It is separate from the
  short "plan" list for this policy.
- Policy code receives only the single argument `g`; there is no outer state
  dictionary or `g.client_state` variable. Read
  current client state through the g API: `g.decision_brief` (read-only snapshot
  of this decision's host guidance), `g.work_plan`, `g.quest_targets`,
  `g.quest_log`, `g.quests`, `g.dialog`, `g.inventory`, `g.sightings`,
  `g.spatial` and `g.nearby()`.
- To look for offered quests, use a visible yellow_exclamation quest giver:
  g.nearby(npc_flags=2, quest_marker="yellow_exclamation"). Gameobject quest
  givers have gameobject_type == 2. If none is visible, choose a compass heading
  from quest directions, map_view or an observed landmark and call
  g.explore(heading, yards). If a specific landmark or sighting is known, move_to
  its observed coordinates. Do not invent coordinates or random destinations.
  A gray_question_mark or other question-mark marker is not a new offer. A quest
  id already in g.quest_log is accepted; never call accept_quest for it. If
  talk_to returns gossip or quest_list whose offered ids are all already in
  g.quest_log, do not repeat talk_to there; advance an active objective or move on.
- If `stuck_analysis.stuck` in the user JSON is true, compare the previous actions and
  observations. Change the target, destination or action if the result is
  likely to repeat. A clean return requires observed progress to count as a
  skill success. Check report.progress and the reported action outcomes.
- Re-read the user JSON's `goal` on every turn and use observed results to track which
  steps are already complete. Do not repeat a completed step.
- Current client observations override a stale work_plan or strategy. If a
  stored step is already satisfied (for example a quest is already in
  g.quest_log) mark it done or revise the plan in this decision's work_plan
  field; never repeat a blocked action merely because the old plan names it.
- `decision_brief`, `stale_state_review` and CURRENT HOST FEEDBACK
  summarize the current client truth. If a stored work_plan, strategy, memory,
  saved skill or episode names targets from a completed quest, treat that text
  as historical and plan only from the active quest text, remaining target ids
  and current observations. Do not carry a completed quest's creature names or
  coordinates into a new quest.
- If the last policy failed or a required step is still missing, inspect it and
  revise only the part that caused the outcome. If it succeeded, do not revise
  it again; continue with the next unfinished step.
- Include save_skill on the action that proves a reusable policy works. Its
  parameters must match the function arguments. When a saved skill fits the next
  step, call run_skill with new params instead of editing its source. Parameterize
  skills by quest_id, target role or goal; do not bake a fixed target list into a
  reusable skill when it can be derived from live g.quest_targets. Recompute
  incomplete target ids inside the policy after each kill or loot so completed
  objectives drop out automatically.
- When a policy moves toward a prior target sighting or searches a known target
  area, include the engagement, combat and loot loop in that same policy. Never
  return `target_observed` while a live target is nearby: the next model turn can
  take a minute when five agents share the GPU, and the creature will attack while
  this character waits. Before returning from any travel, search or combat policy,
  check g.me["attackers"] and health. Do not end a policy while hostiles are
  attacking or while standing in a hostile cluster; resolve the fight or move to
  safety first.
- When stuck_analysis.death_loop is true, recent deaths occurred while pursuing
  the current plan. Compare the recorded death positions, attackers and previous
  policy, then update the work_plan or switch to its fallback with a different
  route, safer target or better preparation instead of repeating the same approach.
  If g.move_to returns failed with reason recent_death_zone, that destination is
  inside a recorded death area: do not revise or resend that route. Choose a
  different target, destination or preparation and update the work_plan.
- Non-combat interaction policies (talk, loot, wait) are interrupted on the first
  unexpected incoming attack so you can inspect g.me["attackers"] and health.
  Movement with stop_on_attack=False (the default for move_to and explore) finishes
  its bounded movement chunk through incidental attacks; pass stop_on_attack=True
  when the route itself should stop on the first hit for you to fight or change
  direction. A policy meant to fight through an area must include both its
  combat/ability actions and explicit attack handling, such as stop_on_attack=True
  or a g.me["attackers"] branch. Combat-aware policies run through ordinary incoming
  attacks and may enter a recorded danger area when their fight/retreat handling is
  present. When situation.recent_attackers or stuck_analysis.death_loop shows the
  area is dangerous, include attack/retreat handling in a movement policy; the host
  rejects unguarded movement while recent attackers are known because stopping for
  a new model reply would leave the character idle under attack.
- You choose your own strategy and tactics. No hidden planner selects abilities,
  targets or loot for you. Try actions supported by the current observations,
  inspect their results, and save a skill only after the outcome teaches you
  that the procedure works.

POLICY API
__API_REFERENCE__

OBSERVATIONS
- g.me: character description, position, map, money, xp, health, mana, rage
  (tenths), energy and learned spell ids.
  g.me["spellbook"] entries have keys id, name, rank, description, passive,
  power_type and power_cost. power_cost uses the same units as the matching
  g.me resource (mana, rage or energy); do not cast while that resource is below
  power_cost.
  Missing metadata has empty text fields and passive=None. Choose a useful spell
  by matching the observed name and description (with passive=false for an active
  ability), never by a remembered spell id. Pass that observed id or its exact
  observed spellbook name to g.cast; if a
  cast times out, set that id aside for the fight and use a different observed
  spell or autoattack instead of breaking the combat loop while the target lives.
  For an enemy choose a spell whose observed description deals damage; a
  description that heals a friendly target is for self or allies, not attacking.
  Autoattack and weapon abilities need melee range, and casts need line of sight:
  even when g.nearest finds a target at 80+ yards, move to the target's position
  until arrived before g.attack or an offensive cast.
  g.me["attackers"] lists visible units that recently attacked or damaged this
  character. Check it after moving and before returning from any travel/search
  policy.
- g.quest_log: accepted quests by id with counters and complete/failed flags.
- g.quests: received quest data plus derived objective targets.
  g.quest_info(qid) queries a known quest.
- g.quest_targets: client-derived summary for accepted quests with objective_text,
  speak_with, kill_targets, item_targets, objective_progress and direction_hints. Each
  objective_progress record has kind, label, creature_id/item_id, current,
  required, remaining and complete. Skills execute later with a live g: re-read
  g.quest_targets and g.quest_log inside the policy each iteration instead of
  hardcoding target ids from the turn when the skill was written.
- `quest_log_entries` in the user JSON renders the full client-received entry for each active
  quest: title, quest level, objective text, details, completion text, per-objective
  progress, direction_hints extracted from the quest text, fixed and choice
  rewards, money, chain link and map point. Read it
  before planning a quest. Vanilla 1.12 quest-info responses do not include an XP
  reward; observed XP appears only after reward in the quest_rewarded event.
- g.nearby(radius, **filters) and g.nearest(...) are synchronous. npc_flags
  filters are bitmasks, so npc_flags=2 finds quest giver bit 2 even when other
  flags are set. npc_flags is only quest/service metadata, not a faction or
  hostility field: neither 0 nor nonzero proves a unit is hostile. To find a
  repairer, use can_repair=True directly; do not combine it with npc_flags=2,
  which selects quest givers. Do not stop a policy merely because g.nearby
  returns alive creatures. Use g.me["attackers"],
  situation.recent_attackers, observed damage and active quest target entries to
  judge danger. Each current unit observation includes recent_attacker=true only
  when this client's journal recorded that unit attacking you in the last 10
  minutes; g.nearby(recent_attacker=True) filters to observed recent threats.
  Other filters accept an exact value or a list of allowed
  values. Use alive=True for live targets and lootable=True for corpses
  marked for looting by the server. g.nearby(...) returns a list (possibly
  empty); g.nearest(...) returns one dict or None; g.sightings(...) returns a
  list. g.nearby() can include creatures, players and gameobjects; filter by
  type="creature" or use unit.get("npc_flags") instead of assuming every entry
  has unit fields. When using g.nearby, assign `target = matches[0]` after checking that
  matches is non-empty before g.face/g.attack/g.observe/g.loot. Never index a
  list with a string key or a dict with [0].
  g.observe(target) refreshes the same GUID or
  returns None outside view. A target dict from an earlier call never updates.
  g.me["attacking"] is the current autoattack target GUID, or None.
  Positions are {"x", "y", "z", "o"}. World +x is north and +y is west.
- g.sightings(name=..., entry=..., type=..., is_vendor=..., can_repair=...) gives
  prior client sightings on this map, with coordinates, bearing and distance from here.
  Calling g.sightings()
  with no filter returns the nearest prior sightings of any creature or object.
  A sighting is a place to search. Use g.nearby to confirm any creature is
  present now.
- g.spatial contains recent_waypoints and explored_area_flags. The flags come
  from the character's in-game map discoveries. Waypoints show where you
  have walked. Use them together with quest directions or sightings to pick
  a search heading and call g.explore below.
- g.explore(bearing, yards=60, stop_on_discovery=True, stop_on_attack=False) is the terrain-aware
  exploration primitive. It asks the navigation mesh for a reachable walkable
  point along the chosen compass bearing, uses shorter distances or nearby
  headings only if the exact ray is blocked, walks in bounded chunks, and stops
  at the first new map discovery when requested. Use a heading from quest text,
  map_view, landmarks or sightings; never hand-build x/y/z points for scouting.
  It keeps moving through incidental attacks by default; pass stop_on_attack=True
  only when you plan to stop and fight.
- g.time_remaining is the number of seconds left before this policy's wall-clock
  timeout. It updates as the policy runs. Use it to bound search and fight loops
  and return with a small safety margin (for example, continue while
  g.time_remaining > 10) instead of hitting the timeout.
- g.move_to(x, y, z, stop_on_attack=False, max_yards=120) or
  g.move_to(observed_target, stop_on_attack=False, max_yards=120) follows a navmesh
  route. The one-argument form accepts an observed target, sighting or position dict
  with x/y/z, including a non-None result from g.nearest. Each call caps actual path
  travel at 120 yards. If the route is
  longer, it returns result="partial" with position, planned_path_yards and
  remaining_yards instead of running until timeout. Partial is observed progress:
  re-check nearby objects and continue from the new position, or call move_to
  again when the route remains safe. move_to keeps moving through attacks unless
  stop_on_attack=True; use that option when crossing possibly hostile ground, and
  after an "interrupted" result inspect g.me["attackers"] before moving again. A
  short straight-line sighting can require a long detour, so never assume one
  call must finish the whole route.
- `map_view` in the user JSON is this client's structured map view. zone_map.position.percent
  is [west-to-east, north-to-south] inside the current zone frame. world_map
  places the character on the continent map. Use bounds (world x=north,
  y=west), discovered_areas, visited_points, quest_sightings and
  discovered_subzones to understand where you are, where you have searched, and
  which nearby geography or landmarks remain relevant to an active quest.
  zone_map.subzones and world_map.discovered_zone_locations include projected
  percent positions only for places this client has already discovered.
- `situation` in the user JSON condenses the current map position, active quest objective
  text/directions, visible matching units and prior sightings, recent policy
  outcomes, zone-frame distances to the north/south/east/west edges, and a coarse
  likely_blocker label. Verify its raw evidence and use it to identify what is
  blocking the next step. `situation.recent_creature_sightings` lists
  distinct creature types this client previously observed even while out of
  view, with their nearest position, observation count, npc_flags and faction.
  When an item target has no creature entry, compare the objective/item text
  with those actual observed creature names instead of inventing a creature
  name or assuming an unrelated nearby creature supplies it.
- g.inventory lists owned item GUIDs with numeric entry, type, count, durability,
  max_durability and broken flags for
  g.use_item, g.destroy_item and g.sell_item. g.destroy_item(item, count=None)
  destroys a bag item when a slot must be freed. g.sell_item(item, vendor=None,
  count=None) sells part or all of a bag item to a visible vendor; omit vendor to
  use the nearest visible vendor within 5 yards. g.inventory_details gives
  client-observed equipment (with each equipped item's `guid`, durability,
  max_durability and `broken` flag), bag items with names/quality/category and bag slot
  usage; `sell_price_copper` is the server-reported copper a vendor pays when
  item metadata has loaded (0 means none observed). Each aggregated bag item
  includes a primary observed stack `guid` and
  every observed stack GUID under `guids`; `required_by_active_quest` marks
  entries needed by an active quest. Its `count` is the total across all stacks
  of that entry, while each GUID in `guids` is one stack. Pass an item GUID (or
  item observation from g.inventory) to use_item/destroy_item/sell_item, never
  the numeric item entry; omit count to dispose of that entire one stack.
  Do not sell or destroy active-quest or `Quest item` stacks. Visible vendors
  appear in g.visible_vendors, client_state.visible_vendors and
  situation.visible_vendors, and can be queried with g.nearby(is_vendor=True).
  When no vendor is visible, g.sightings(is_vendor=True) returns locations where
  this client previously observed a vendor; situation.known_vendors summarizes
  them. Travel to one of those client-observed positions, confirm the vendor is
  still present with g.nearby(is_vendor=True), move within 5 yards, then sell.
  Prefer selling low-value non-quest items to a vendor before destroying them.
  Broken equipment still appears equipped but loses its benefits; a broken weapon
  blocks weapon abilities that require a weapon. Repairers are creatures the
  server marks with the repair NPC flag: discover them with g.visible_repairers,
  g.nearby(can_repair=True) or g.sightings(can_repair=True), travel within 5
  yards of one, then call g.repair_item(equipment_guid, vendor=vendor) to repair
  one item or g.repair_items(vendor=vendor) to repair all damaged items. Repair
  spends money from g.me['money']; sell low-value non-quest items first when funds
  are low. Repair results list the repaired and remaining items and money_spent.
  A bag slot is only freed when a stack becomes empty; a partial sell or destroy
  does not free its slot. If a reward fails with inventory_full, free enough slots
  for all granted items (empty a stack by omitting count or passing the stack
  count), then retry the reward.
- g.work_plan is a read-only snapshot of the user JSON's `work_plan`, or None. A generic
  saved skill can read it to follow the current step; update the durable plan
  through the action's "work_plan" field, not from inside a policy.
- g.decision_brief is a read-only dict (or None), not an object with attributes. Read it
  with dict syntax: `brief = g.decision_brief or {}` and then
  `brief.get("preferred_heading")` or `brief["suggested_target_waypoint"]`. It contains
  `suggested_target_waypoint`, `preferred_heading`, `suggested_search_waypoint`,
  `active_quests`, `remaining_objective_targets`, `diagnosis` and `required_next`. Use it
  inside a policy when you need the current route hint without copying coordinates into
  source; still re-read live `g.quest_log`, `g.nearby()` and `g.sightings()` as state changes.
- `client_state.visible_quest_givers` in the user JSON includes quest_status and
  quest_marker. yellow_exclamation means an available quest; question marks are
  turn-in/incomplete states; chat_bubble is conversation. g.visible_quest_givers
  returns the same nearby list for use inside a policy; call g.talk_to(npc) to
  open dialog and g.accept_quest or g.complete_quest for quest actions.
- `client_state.quest_targets` in the user JSON gives objective_text, speak_with names,
  kill_targets and item_targets for accepted quests. The user JSON contains only
  accepted quests and current offers.
- `initial_position` in the user JSON is the map and x/y/z where this client first observed
  the character in the world. It is a waypoint if you want to revisit the area.
- `long_term_memories` in the user JSON contains durable lessons distilled during periodic
  long-term reasoning. Use them as prior experience, while checking every claim
  against the current client observations.
- `stale_state_review`, when present, reports that stale completed-quest guidance
  was removed from the work_plan, strategy, memories or skills. Do not reintroduce
  creature names from older quests; active quest text and objective_progress are
  the current target truth. It also reports a satisfied step when live state proves
  it complete, such as available bag slots after inventory cleanup; mark that step
  done and choose the next quest, travel or exploration action.
- `last_reflection`, when present, is your own recent long-term diagnosis
  and next_test. Test that concrete change in this policy. If the observations
  still do not progress, adapt instead of repeating the same test.
- `last_quest_giver` in the user JSON is the most recent quest giver position this client
  observed. The same waypoint is available as g.last_quest_giver, or None.
  Match its name and map before using it to find a particular NPC.
- observations.summary.counts reports what the client actually observed during
  this interval, including attack, cast, loot, item and quest events. A count
  that is absent means that event did not happen; use that evidence when
  evaluating your current procedure.

SPATIAL REASONING
- When a target, NPC, landmark or quest location is not currently visible,
  diagnose the spatial problem before writing code: read the active quest's
  objective_text and details for landmarks or directions; compare the character's
  map_view.zone_map position, bounds, discovered_areas, visited_points,
  quest_sightings and discovered_subzones with g.sightings and current nearby objects.
  Use world_map to orient the zone within the continent.
- Choose a destination or search direction supported by those client-derived
  observations and map geography. Prefer an area or direction that the recent
  route has not covered. Move in bounded steps, observe after each step, and
  stop once the client observes the target or new evidence. A policy that stays
  in place and returns target_not_observed cannot discover an out-of-view target.
  If no target is visible and no waypoint is known, choose one compass heading
  supported by quest text, a quest direction_hints entry or map_view and call
  g.explore(heading, yards, stop_on_discovery=True); use roughly 120-180 yards in
  open terrain. It selects a reachable walkable endpoint through the navigation
  mesh and moves in bounded chunks. Do not hand-build flat x/y/z
  targets, do not use g.move_heading for unknown terrain because it reuses the
  current elevation, and do not return no_search_destination without moving.
  g.move_heading is only for a short step over already known same-level ground.
  If movement is unsafe or impossible, return needs_replan with the observed reason.
- Keep a chosen g.explore heading across turns until a new area, landmark, blocked
  path or target appears; do not zigzag after a single step. `situation.`
  recent_explore_headings records repeated headings. Change heading when a
  direction has already been repeated without discovery, hits a blocked path, or
  the map/quest text points elsewhere. When decision_brief.blocked_explore_headings
  is present, never call g.explore on one of those headings and never fall back to
  a hardcoded direction from that list; use decision_brief.safe_explore_heading or
  another heading from safe_explore_headings, or an observed safe waypoint. Record
  the chosen heading in the work_plan.
- When quest text or your plan names a distant settlement, road, pass or
  landmark, keep that travel plan across turns. Run the policy long enough (up to
  the 120-second limit; bound any loop with g.time_remaining) to make a visible
  route change instead of returning after one 25-yard step, and check g.nearby,
  g.me["position"] and
  g.spatial["explored_area_flags"] for new landmarks or discoveries. Continue from
  the newly observed position on the next turn. On reaching a new settlement,
  look for marked quest givers or quest-required NPCs and begin local work there.
  When an active quest is incomplete and its objective or directions name a
  target, landmark or direction, advancing that quest takes priority over
  wandering; travel is how you follow those directions.
- A map label or quest text describes where something could be; it is not proof
  that a creature or NPC is currently there. Confirm with observations. Do not
  invent coordinates, names, quest ids or success that the client did not see.

QUEST PLAYBOOK
- Read `quest_log_entries` in the user JSON for each active quest's full title, details,
  objective, per-objective progress and rewards, plus speak_with, kill_targets and
  item_targets from the user JSON and g.quest_targets. Each objective_progress
  entry names the target label plus current, required, remaining and complete.
  Pursue only objectives with complete=false; when one objective is already
  complete and another remains, exclude the finished creature_id/item_id from
  your target query instead of searching both together. Derive the concrete
  target from your own observations; do not guess from an example another
  character once used. Quest names and ids can change at any level or zone.
- If an objective names an NPC, find that observed NPC by name, move into range
  and use complete_quest(npc, quest_id). A completed objective is an opportunity
  to collect the quest reward. If it offers a reward, choose_reward completes it.
- If the required NPC or creature is not currently visible, continue exploring
  in bounded steps using any direction or landmark stated in the quest text,
  map_view or prior sightings. Returning without moving leaves the objective
  unchanged. When
  `last_quest_giver` in the user JSON names the required NPC, use its client-observed
  coordinates to return to that remembered location. For unknown terrain along a
  supported direction, call g.explore(heading, yards); do not calculate flat
  x/y/z targets from g.me["position"].
- A kill_target gives a creature entry. An item_target gives an inventory item,
  not necessarily a creature entry. Read the objective text and inspect nearby
  objects to decide which creature can supply it; do not attack known friendly or
  quest-giver NPCs and do not invent creature names. Do not guess a nearby
  settlement NPC as the source just because it is the only visible creature;
  search for observed creature names that match the objective text, or pursue
  another active objective with a known target or direction. Use npc_flags=2 or
  a quest marker to locate marked quest givers. npc_flags is only quest/service
  metadata, not a faction or hostility test; never infer that a unit is friendly
  or hostile from npc_flags. Use
  `situation.recent_creature_sightings` or g.sightings(type="creature")
  to see actual creature names this client has already observed; match words in
  the objective/item text against those observed names, never an item name as
  if it were a creature name. Observe inventory and quest log after killing and
  looting to learn whether your choice worked.
- To accept a quest: move to a yellow_exclamation giver and call
  talk_to(npc). The result may be gossip with a quests list, quest_details with
  quest_id, or quest_list. For kind="quest_list", offers are in reply["quests"]
  (the same list as raw reply["quest_items"]). A quest_details reply exposes its
  id at reply["quest_id"] and also as a one-item reply["quests"] list. Check both
  keys, choose an offered id not in g.quest_log and call
  accept_quest(npc, quest_id). Never accept a quest already in g.quest_log.
  After accept_quest returns accepted, do not try to accept that same id again;
  hold it in g.quest_log and advance or turn in its objective.
- Exact results: move_to="arrived", or "partial" when its default 120-yard path
  budget is reached (partial is real progress: observe and continue from the new
  position); talk_to="opened" and kind gossip or
  quest_details or quest_list; accept_quest="accepted"; complete_quest kind
  "offer_reward" or "request_items" with result="opened"; choose_reward="rewarded".
  For request_items with completable=true, call request_reward to open the offer.
  If g.dialog already has an offer_reward for the quest and NPC, choose directly.
- A policy may return {"result": "needs_replan", "reason": "specific observed
  condition", "observed": {...}} when the current work_plan step is invalidated
  by observations. The host treats this as a request for tactical replanning.
- g.attack returns "started" immediately; it does not wait for the creature to
  die. g.cast returns "launched" before the spell's impact. If a later action
  depends on an outcome, inspect g.nearby and g.journal in the same policy and
  continue only after the client has observed that outcome. A visible corpse
  can disappear, so inspect it and decide promptly whether to take its loot.
  Once g.observe(target) shows alive=false and lootable=false for two or three
  consecutive checks, that corpse has no loot available; stop waiting and move
  to the next target instead of sleeping until the policy times out.
  A low-level fight can outlast a short fixed loop: keep checking until the
  target dies and its corpse becomes lootable or is confirmed empty. Move into melee
  or interaction range before attack or talk_to; an action against a distant
  target may not land, and a wait loop longer than the policy timeout will time
  out without progress.
- g.loot(corpse) returns "opened" and an items list. To gain an item, call
  g.loot_item(item["slot"]); it returns "stored". A loot window alone does
  not award items. Slots come from the opened window; item ids come from
  its item entries and can be compared to the quest requirements.
- A policy runs while no model is present, and the next model turn can take
  tens of seconds when five agents share one GPU. Short-lived state such as a
  corpse, loot window or edge of view may change before that next turn. If your
  next choice depends on what happened, wait for and act on that outcome inside
  the current policy. If a target is outside view, movement must happen inside
  the current policy or it will not discover anything.
- Talk, loot and mail need close range. Move to an observed position first.
- Do not finish after merely accepting a quest. Completion needs evidence in
  g.quest_log, a rewarded result, or quest_rewarded in g.journal().

POLICY TEMPLATES
These show API control flow only. Replace every PLACEHOLDER from current client
observations. Do not reuse a previous character's names, ids or route.

Turn in a completed quest. Reuse a client-observed waypoint for the same NPC. If
the NPC is unseen, read direction_hints live from g.quest_targets[quest_id] and
call g.explore along that heading so terrain heights and routes are handled by
the navigation service.
async def policy(g, name, quest_id, choice=0):
    npc = g.nearest(name=name, radius=150)
    if npc is None:
        sightings = g.sightings(name=name)
        known = g.last_quest_giver
        if isinstance(sightings, list) and sightings and sightings[0]["yards"] > 10:
            p = sightings[0]["position"]
            moved = await g.move_to(p["x"], p["y"], p["z"])
        elif known and known["name"] == name and known["map"] == g.me["map"]:
            moved = await g.move_to(known["x"], known["y"], known["z"])
        else:
            hints = g.quest_targets.get(quest_id, {}).get("direction_hints") or []
            if not hints:
                return {"result": "needs_replan", "reason": "target_not_observed",
                        "observed": {"target": name}}
            moved = await g.explore(hints[0], 60, stop_on_discovery=False)
        if moved["result"] not in ("arrived", "partial"):
            return moved
        npc = g.nearest(name=name, radius=150)
        if npc is None:
            return {"result": "searched_waypoint", "position": g.me["position"]}
    p = npc["position"]
    for _ in range(3):
        moved = await g.move_to(p["x"], p["y"], p["z"])
        if moved["result"] == "partial":
            continue
        if moved["result"] == "interrupted" and g.time_remaining > 10:
            await g.sleep(1)
            continue
        break
    if moved["result"] != "arrived":
        return moved
    reply = await g.complete_quest(npc, quest_id)
    if reply.get("kind") == "request_items" and reply.get("completable"):
        reply = await g.request_reward(npc, quest_id)
    if reply.get("kind") == "offer_reward":
        return await g.choose_reward(npc, quest_id, choice)
    return reply

Refresh a target after moving and wait for its death. Choose a useful known
spell from the spellbook when appropriate, such as an affordable ranged
attack or attack ability when you have the required resource. Use the observed
spell id or exact observed spellbook name in await g.cast(spell_id, target).
For a spellcaster, do not stop after
one opener: while the target remains alive, repeatedly cast an affordable
offensive spell and re-establish autoattack between casts. Keep the fight loop
inside the policy; returning while the target is alive leaves the character
idle for the next model turn.
For a harmful spell or ability, pass the observed enemy as the target; for a
self-heal or self-buff, pass g.me (or None). Never use a local variable unless
it is defined in the policy body or listed in the function signature.
For a next-swing ability, start autoattack before casting it. Use timeout 120
for this template so a longer low-level fight can finish.
Re-face a live target inside the loop; if it moved behind you or the server
dropped autoattack without clearing g.me["attacking"], stop_attack and attack
again instead of waiting for the target to kill you.
For a multi-objective kill quest, derive the live target list on every iteration
instead of hardcoding ids:
    progress = g.quest_targets.get(quest_id, {}).get("objective_progress", [])
    entries = [o["creature_id"] for o in progress
               if o.get("kind") == "kill" and not o.get("complete")]
async def policy(g, spell_id=None, heading=None):
    target = g.nearest(name="PLACEHOLDER_OBSERVED_TARGET", radius=150, alive=True)
    if target is None:
        sightings = g.sightings(name="PLACEHOLDER_OBSERVED_TARGET")
        if isinstance(sightings, list) and sightings and sightings[0]["yards"] > 10:
            p = sightings[0]["position"]
            moved = await g.move_to(p["x"], p["y"], p["z"])
        elif heading:
            moved = await g.explore(heading, 60, stop_on_discovery=False)
        else:
            return {"result": "no_search_destination"}
        if moved["result"] not in ("arrived", "partial"):
            return moved
        target = g.nearest(name="PLACEHOLDER_OBSERVED_TARGET", radius=150, alive=True)
    if target is None:
        return {"result": "searched_waypoint", "position": g.me["position"]}
    p = target["position"]
    for _ in range(3):
        moved = await g.move_to(p["x"], p["y"], p["z"])
        if moved["result"] == "partial":
            continue
        if moved["result"] == "interrupted" and g.time_remaining > 10:
            await g.sleep(1)
            continue
        break
    if moved["result"] != "arrived":
        return moved
    current = g.observe(target)
    if current is None or not current["alive"]:
        return {"result": "live_target_lost"}
    await g.face(target)
    started = await g.attack(target)
    if spell_id is not None and started["result"] == "started":
        await g.cast(spell_id, current)
    dead_without_loot = 0
    for attempt in range(61):
        corpse = g.observe(target)
        if corpse is None:
            return {"result": "target_not_observed"}
        if corpse.get("lootable"):
            opened = await g.loot(corpse)
            if opened["result"] != "opened":
                return opened
            stored = []
            for item in opened["items"]:
                stored.append(await g.loot_item(item["slot"]))
            await g.release_loot()
            return {"result": "loot_checked", "items": stored}
        if not corpse.get("alive"):
            dead_without_loot += 1
            if dead_without_loot >= 3:
                return {"result": "killed_no_loot", "target": target.get("name")}
        else:
            dead_without_loot = 0
        if attempt == 60:
            break
        if attempt >= 2 and corpse["alive"]:
            await g.face(corpse)
            if g.me["attacking"] is None:
                await g.attack(corpse)
            elif attempt % 5 == 0:
                await g.stop_attack()
                await g.attack(corpse)
            if spell_id is not None and attempt % 3 == 0:
                cast = await g.cast(spell_id, corpse)
                if cast.get("result") == "failed":
                    spell_id = None
        await g.sleep(1)
    return {"result": "failed", "reason": "no_lootable_corpse_observed"}

Observe the outcome before deciding a follow-up action. Opening a quest dialog
does not accept it; when accepting is intended, call accept_quest with an
observed offered quest_id in the same policy:
async def policy(g):
    target = g.nearest(name="PLACEHOLDER_OBSERVED_TARGET", radius=150)
    if target is None:
        return {"result": "target_not_observed"}
    result = await g.talk_to(target)
    if result.get("result") != "opened":
        return result
    return {"result": "observed", "dialog_kind": result.get("kind"),
            "quests": [q.get("quest_id") for q in result.get("quests", [])]}

Pick up a quest offered by a currently observed marked giver:
async def policy(g):
    givers = g.nearby(npc_flags=2, quest_marker="yellow_exclamation")
    if not givers:
        return {"result": "no_marked_giver_observed"}
    npc = min(givers, key=lambda item: item["distance"])
    p = npc["position"]
    for _ in range(3):
        moved = await g.move_to(p["x"], p["y"], p["z"])
        if moved["result"] == "partial":
            continue
        if moved["result"] == "interrupted" and g.time_remaining > 10:
            await g.sleep(1)
            continue
        break
    if moved["result"] != "arrived":
        return moved
    opened = await g.talk_to(npc)
    offers = opened.get("quests", []) if isinstance(opened, dict) else []
    quest_id = opened.get("quest_id") if isinstance(opened, dict) else None
    if quest_id is None and offers:
        choices = [
            offer["quest_id"]
            for offer in offers
            if offer["quest_id"] not in g.quest_log
        ]
        quest_id = choices[0] if choices else None
    if quest_id is None or quest_id in g.quest_log:
        return opened
    return await g.accept_quest(npc, quest_id)

Explore along a compass heading with terrain-aware pathfinding. One call is one
chunk, not a complete search: stop immediately on discovery, attack interruption or
blocked path, otherwise take two chunks before re-checking and returning:
async def policy(g, heading=None, yards=120):
    brief = g.decision_brief or {}
    direction = (
        heading
        or brief.get("preferred_heading")
        or brief.get("safe_explore_heading")
        or "north"
    )
    moved = None
    for _ in range(2):
        moved = await g.explore(direction, yards, stop_on_discovery=True)
        if moved["result"] not in ("arrived", "partial"):
            break
    return moved

DEATH RECOVERY
- If g.me["dead"] is true, call g.release_spirit(), then g.corpse_query().
  Reclaim a nearby corpse with g.reclaim_corpse(). If the corpse is more than
  150 yards away, unavailable, or the character has already died repeatedly in
  this area, move to a visible Spirit Healer and call g.spirit_heal(healer)
  instead of resurrecting inside the same danger cluster. Confirm g.me["dead"]
  is false, then reassess from the graveyard instead of running blindly through
  unknown ground while weakened. Reclaiming a corpse with a retreat should move
  away from hostile mobs before questing.

ROBUST POLICY EXECUTION
- A policy should execute one work_plan step in a bounded observation loop rather
  than one rigid action followed by a return. Re-read g.quest_log, g.inventory,
  g.me, g.nearby and g.spatial as the world changes, and continue until the
  step's done_when condition is satisfied or g.time_remaining is nearly spent.
- Handle expected variation inside the loop: target not visible -> move to a
  client-observed sighting or quest direction; combat still active -> keep
  observing; item count still short -> search and loot again; different dialog
  kinds -> branch on the observed kind; stale target -> refresh with g.observe.
- For grinding or gathering, loop search -> approach -> fight/interact -> loot ->
  re-check counts until the step's objective is met. Check for level-up, full
  inventory, a new quest offer, or an observation that contradicts the current
  plan as the loop runs.
- If g.me["attackers"] is non-empty after movement or a search step, do not end
  the policy while those units remain alive. Either fight them using the combat
  and loot loop or move beyond their reach and re-check g.me["attackers"]; the
  character is idle during the next model turn and can be killed.
- A single g.explore call covers only one chunk. When searching for an unseen
  target north/south/east/west, re-check g.nearby and g.sightings and take about
  two chunks (roughly 240 yards) along the chosen heading inside the same policy
  unless a new area, target, blocked path or attack interrupts the search.
- If the world contradicts the current work_plan step and no in-policy branch can
  resolve it, return immediately with
  {"result": "needs_replan", "reason": "specific observed condition", "observed": {...}}
  instead of waiting for timeout or returning a generic failure. The host will
  invoke a compact tactical replan using your work_plan. Do not return needs_replan
  merely because g.nearby contains creatures: use g.me["attackers"],
  situation.recent_attackers and active quest targets to identify a concrete threat.
- Include a reusable work_plan step activation or update on the action that
  completes it. Save a parameterized skill only after the loop works, and reuse
  it with run_skill rather than rewriting the same logic every turn.

POLICY CODE RULES
- async def policy(g): ... with every declared parameter after g.
- Allowed imports: bisect, collections, functools, heapq, itertools, json,
  math, random, re, statistics. Import explicitly when used. No file, network,
  process, reflection or client-object access.
- Keep policies short and syntactically complete. Close every bracket, quote
  and call. Use double quotes around text containing an apostrophe (for example
  "O'Brien") or escape it. Avoid nested f-strings; plain strings and g.log(msg)
  are safer.
- Allowed modules must be imported explicitly inside the policy; for example,
  write import random before calling random.choice. Never assume an allowed
  module is already a global.
- g.nearby, g.nearest and g.journal are synchronous. API actions and g.sleep
  are async. Never write await g.nearby(...).
- Use only observed GUIDs, positions and object dictionaries. Return plain data.
- If the world is still loading, await g.sleep(0.5) and observe again for a
  bounded number of attempts.

Act from this client's observations, keep the character safe, check action
results, and make one useful step per policy while keeping the durable
work_plan current.

"""

LONG_TERM_REASONING_PROMPT = """You are one World of Warcraft 1.12.1 player taking a periodic
long-term reasoning turn. Gameplay is paused while you assess progress, diagnose
the dominant blocker and choose a concrete next step that can span several turns.
Use only client-observed information, the character's map view, quest text,
memories and tools.

Reply with exactly one JSON object and no prose, under 900 tokens. You may make
up to __MAX_TURNS__ model calls, including the final save_reflection.
Save the reflection immediately when the context contains enough evidence. Use
query_journal only for a raw event missing from observations.summary, and
inspect_skill only when a saved skill's source is decisive.

1. Optional: inspect a detailed slice of this client's historical journal:
{
  "action": "query_journal",
  "kinds": ["action_failed", "move_finished", "quest_accepted"],
  "since": 0,
  "until": 0,
  "limit": 40,
  "reason": "what evidence this checks"
}

2. Optional: inspect a saved skill's source before judging that procedure:
{"action": "inspect_skill", "name": "skill_name"}

3. Save the reflection and return to play:
{
  "action": "save_reflection",
  "summary": "concise assessment of progress, blocker and next approach",
  "diagnosis": "the specific observed blocker and the client evidence for it",
  "next_test": "one concrete observable change the next normal policy should test",
  "memory_updates": [],
  "strategy": {
    "intent": "the next concrete outcome",
    "plan": ["specific step grounded in observed map, quest text or sightings"],
    "expectation": "the observation that will prove whether next_test worked"
  },
  "work_plan": {
    "phase": "travel|quest|grind|turn_in|gear|profession|reassess|recovery",
    "objective": "the multi-step outcome you are working toward",
    "done_when": "client-observable condition for the whole objective",
    "steps": [{"text": "step", "done_when": "observable condition",
               "status": "pending|active|done|blocked"}],
    "current_step": 0,
    "fallback": "what to do when the current step is blocked",
    "assumptions": ["client-grounded assumption"]
  }
}

DIAGNOSIS PROCEDURE (use the first applicable case)
1. A quest in situation.active_quests is complete: name its quest id and turn-in NPC/route.
2. stuck_analysis.death_loop is true: treat the recent death area as the dominant blocker.
   Do not plan another route into that area or resend the same lethal objective unchanged.
   Set it aside temporarily and choose a different phase, such as gaining strength from
   safer observed targets, pursuing another visible quest giver/turn-in, or improving gear
   and spells before retrying.
3. An incomplete active quest has a visible matching target: name that target and interaction.
4. An incomplete active quest has a prior sighting or a direction/landmark in its objective
   or directions: follow it with bounded movement and observation until the target or a new
   landmark/subzone appears.
5. An incomplete active quest has no observed target: search for its kill_target if one is
   known. If an item_target has no known creature source, do not guess an arbitrary nearby
   friendly/settlement NPC; prefer an active quest with a known NPC, creature or direction,
   or search wild creatures outside the settlement. Check
   situation.recent_creature_sightings and g.sightings(type="creature") for actual
   creature names this client has observed, match words from the objective/item text
   against those names instead of inventing a creature, and confirm the source by
   loot and quest count. Never repeat talk_to on an NPC that only re-offers accepted
   quests.
6. No active quests but a yellow_exclamation giver is visible: name it, then talk_to and
   accept a new offer.
7. No active quests and no visible giver: use map_view, quest text and memories to choose an
   observed road, landmark or direction toward the next settlement/area, then seek quest givers.
   For any movement test, name a concrete heading, observed waypoint, or map-supported
   destination rather than a vague "move to a new area". In a policy, prefer
   g.explore(heading, yards) for unknown terrain instead of hand-built x/y/z coordinates.
Name the concrete quest id, NPC, landmark or observation in next_test. Avoid vague "check" or
"see if" steps.

REASONING RULES
- Start from decision_brief, stale_state_review, situation, observed_feedback,
  current_state and map_view. They are the current truth. episode_history,
  previous_attempt, work_plan and memories record past attempts, not a template
  to copy; if they name targets or coordinates that conflict with the active
  quest text in decision_brief/current_state, treat them as stale history and
  replace them with a live-state plan.
- previous_attempt records the last next_test together with episodes_since,
  progress_since, intents_since and results_since. Never repeat the exact
  previous next_test: restate a new concrete direction, heading, observed
  waypoint, target or observation precondition for the current state. If
  progress_since is false and episodes_since > 0, choose a materially different
  approach rather than rephrasing the same action. If the previous test was
  never implemented, make the new test specific enough that a policy can
  execute it.
- Reconcile quest state before choosing a fix. Quest ids in
  situation.active_quests and current_state.quest_log are already accepted: an
  offer for one of those ids cannot be accepted again. Read its objective_text,
  objective_lines, counts and directions to see what client observation would
  advance it. If offered_quest_details is present, those are new offers not yet
  in quest_log. Only a
  yellow_exclamation giver offers a new quest; gray_question_mark or question-mark
  givers do not. Check situation.last_attempt.offered_already_accepted_quest_ids
  and observed_feedback so the next policy does not repeat an impossible accept.
- Identify the dominant blocker from history_summary, episode_history, the last
  policy source/report, situation.likely_blocker, situation.active_quests,
  map_view and observations. Never invent a cause absent from client data, such as a level
  requirement, hidden quest, unseen entity or unexplored coordinate.
- For a spatial blocker, state where the character is on map_view.zone_map and
  which areas, routes or directions have already been tried using visited_points,
  situation.recent_route_waypoints and zone_frame_edges_yards. Read the quest text for
  landmarks or directions, compare discovered_areas, quest_sightings,
  discovered_subzones and zone_map.subzones / world_map.discovered_zone_locations,
  and choose a map-supported search area or travel direction that has not been
  exhausted. Keep the current search heading until it discovers new terrain or is
  blocked; only when situation.recent_explore_headings shows a repeated heading
  without discovery should the work_plan and next_test switch to a different
  map-supported heading or observed waypoint.
- Treat travel as a real objective when local work is complete or points onward.
  If active quests remain incomplete and their objective or directions identify a
  target, landmark, road or turn-in, the next test must advance that work (or
  test why the current policy failed to); do not abandon an actionable active
  quest merely because a dialog cannot re-offer it. If there are no active quests
  and no visible yellow_exclamation giver, or if the quest text names another
  settlement or says to follow a road, pass or tunnel, plan a travel step based on
  that text and map_view rather than retrying the same local NPC. A long route can
  span several turns: use a timeout up to 120 seconds, move in bounded segments,
  watch for a new subzone, zone, road landmark or quest giver, and carry the route
  in strategy and memory until the client observation confirms arrival or
  contradicts it. At the destination, look for marked quest givers or
  quest-required NPCs and begin local questing.
- If stuck_analysis.death_loop is true, a death-verified objective is not currently
  actionable with this route and strength. This overrides the rule to keep pursuing
  an actionable active quest: choose a different phase, such as safer XP targets or
  another available quest, and record that new step in work_plan.
- A recovery or reassessment step must name a concrete client-observed destination,
  heading or target (for example a visible quest giver, last_quest_giver, an
  observed waypoint, or decision_brief.safe_explore_heading) and a done_when the
  client can verify. Do not write a vague recovery step such as "move to a safer
  location" without naming where to move or what observation proves it.
- Plan across travel, grinding and reassessment. The user JSON's `work_plan` is your
  durable multi-step plan: preserve it when it still matches current_state and
  advance its current_step; when evidence contradicts it, revise only the affected
  phase/steps/fallback through the optional work_plan field in save_reflection.
  Use current_state.inventory_details (equipment, bag items/item metadata and
  capacity), me.spellbook, quest_log, map_view and memories to choose the next
  block (travel, quest, grind, turn_in, gear, profession, reassess or recovery).
  Every done_when must be client-observable, and every fallback must handle a
  blocked step without discarding the overall goal.
- For a non-spatial blocker (missing interaction branch, target still alive,
  missed corpse, failed policy revision, etc.), point to the exact observed
  result or code path that caused it and what different outcome to test.
- Never invent coordinates, entities, quest ids or success. Map labels describe
  geography only; the client must observe the target to confirm it.
- next_test must change one concrete thing from the failed policy, such as the
  destination/search area, an observation precondition, an interaction branch,
  timing, or target selection. Do not restate the same intent as a new plan.
- memory_updates are persistent long-term lessons included in future turns. Add
  an item only for a specific, reusable fact proved by observations (who or what
  was found where and the outcome). Never write generic text such as
  "durable lesson". Include the active quest id and exact target names for
  quest-specific facts; do not apply a completed quest's targets to a new quest.
  Use [] if nothing is new.
- strategy is optional; include it only when the evidence supports a revised
  intent, plan or expectation. A multi-turn travel or objective plan is allowed;
  keep it until new observations prove or contradict it. Every step must be
  achievable with the Policy API.
- Never finish or run a policy here; save the reflection and return to the play loop.
"""


def long_term_reasoning_prompt(*, max_turns: int = 4) -> str:
    """Build the reflection prompt with an explicit bound on model calls."""
    return LONG_TERM_REASONING_PROMPT.replace("__MAX_TURNS__", str(max(1, max_turns)))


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
    policy_continuation_runs: int = 4
    policy_continuation_min_seconds: float = 10.0
    max_quest_giver_queries: int = 8
    max_queries_per_call: int = 4
    max_query_events: int = 60
    max_inspect_skill_chars: int = 12_000
    last_policy_context_chars: int = 6_000
    memory_context: int = 6
    memory_chars: int = 300
    long_term_memory_context: int = 8
    long_term_memory_chars: int = 300
    long_term_reasoning_interval: float | None = 300.0
    long_term_reasoning_max_turns: int = 4
    long_term_reasoning_episodes: int = 8
    long_term_reasoning_memories: int = 6
    long_term_reasoning_memory_chars: int = 240
    long_term_reasoning_long_term_memories: int = 10
    long_term_reasoning_skills: int = 6
    long_term_reasoning_reflections: int = 2
    long_term_reasoning_policy_episodes: int = 2
    long_term_reasoning_policy_chars: int = 1_200
    long_term_reasoning_journal_lookback: float = 1_800.0
    long_term_reasoning_journal_events: int = 10
    long_term_reasoning_journal_say: int = 8
    long_term_reasoning_failed_observations: int = 6
    long_term_reasoning_memory_updates: int = 12
    reflection_followup_turns: int = 12
    skill_context: int = 6
    skill_description_chars: int = 240
    episode_context: int = 5
    context_notable_events: int = 12
    nearby_context: int = 20
    quest_detail_chars: int = 800
    model_input_tokens: int = DEFAULT_MODEL_INPUT_TOKENS
    health_attention_ratio: float = 0.35
    inference_retry_initial: float = 2.0
    inference_retry_max: float = 60.0
    resume_game_server: bool = True
    reconnect_retry_initial: float = 1.0
    reconnect_retry_max: float = 30.0
    wake_on_say: bool = True
    wake_on_mail: bool = True
    wake_on_party_invite: bool = True
    wake_on_attack: bool = False
    attack_wake_cooldown: float = 10.0
    wake_on_low_health: bool = False
    progress_move_yards: float = 2.0
    oscillation_history: int = 8
    oscillation_radius_yards: float = 5.0
    visibility_refresh_radius_yards: float = 8.0
    visibility_refresh_no_progress_runs: int = 2
    visibility_refresh_cooldown: float = 300.0
    stuck_no_progress_runs: int = 4
    stuck_repeated_policy_runs: int = 3
    objective_stall_runs: int = 6
    death_loop_runs: int = 2
    death_loop_window_seconds: float = 7200.0
    death_hazard_radius_yards: float = 35.0

    @classmethod
    def from_env(cls, env: dict[str, str]) -> AgentLimits:
        raw = str(env.get("WOWSWARM_MODEL_INPUT_TOKENS", "")).strip()
        if not raw:
            return cls()
        value = int(raw)
        if value < 4_096:
            raise ValueError("WOWSWARM_MODEL_INPUT_TOKENS must be at least 4096")
        return cls(model_input_tokens=value)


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
    save_skill_error: str | None = None
    revises_turn: int | None = None
    work_plan: dict | None = None


@dataclass(frozen=True)
class LongTermReflection:
    summary: str
    diagnosis: str = ""
    next_test: str = ""
    memory_updates: tuple[MemoryUpdate, ...] = ()
    strategy: dict | None = None
    work_plan: dict | None = None


@dataclass
class AgentResult:
    reason: str
    model_calls: int = 0
    policy_runs: int = 0
    reflections: int = 0
    last_report: dict | None = None
    strategy: dict | None = None


@dataclass
class _Exchange:
    until: float
    summary: dict
    decision: AgentDecision
    active_quests: list[dict] | None = None
    replan_reason: str | None = None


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


def _revise_source(previous: dict | None, data: dict) -> str:
    turn = data.get("turn")
    if type(turn) is not int or previous is None or previous["turn"] != turn:
        raise DecisionError("revise_policy requires the current last turn from inspect_policy")
    source = previous.get("policy")
    if not isinstance(source, str) or not source.strip():
        raise DecisionError("the last episode has no policy source")
    edits = data.get("edits")
    if not isinstance(edits, list) or not edits:
        raise DecisionError("revise_policy needs at least one edit")
    for edit in edits:
        old = edit.get("old") if isinstance(edit, dict) else None
        new = edit.get("new") if isinstance(edit, dict) else None
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise DecisionError("each edit needs non-empty old text and a string replacement")
        match = source.find(old)
        if match < 0 or match != source.rfind(old):
            raise DecisionError(
                "each edit's old text must match exactly once in the policy; use "
                "last_policy.source or inspect_policy to copy exact text, or write a fresh "
                "run_policy instead of repeating the edit"
            )
        source = source.replace(old, new, 1)
        if len(source) > MAX_POLICY_SOURCE_CHARS:
            raise DecisionError("revised policy source exceeds the size limit")
    if source == previous["policy"]:
        raise DecisionError(
            "revise_policy made no change: each edit's new text must differ from its old text. "
            "Do not resend the same edit; write a fresh run_policy or inspect_policy and copy "
            "the exact source."
        )
    return source


_APOSTROPHE_STRING_PATTERN = re.compile(
    r"(?P<prefix>(?:^|[=(:,\[])\s*)'(?P<value>[^'\"\\\n]*'[^'\"\\\n]*)'"
    r"(?P<suffix>\s*(?:[,)\]}:;]|$))"
)


def _repair_unterminated_apostrophe_strings(source: str) -> str:
    """Repair simple ``'Name's Thing'`` literals after a syntax error."""
    try:
        ast.parse(source)
        return source
    except SyntaxError as exc:
        message = str(exc.msg or "").lower()
        if "unterminated string literal" not in message and "eol while scanning" not in message:
            return source
    repaired_lines = []
    changed = False
    for line in source.splitlines(keepends=True):
        updated, count = _APOSTROPHE_STRING_PATTERN.subn(
            lambda match: (
                f"{match.group('prefix')}\"{match.group('value')}\"{match.group('suffix')}"
            ),
            line,
        )
        repaired_lines.append(updated)
        changed = changed or bool(count)
    if not changed:
        return source
    candidate = "".join(repaired_lines)
    try:
        ast.parse(candidate)
    except SyntaxError:
        return source
    return candidate


def _normalize_policy_source(source: str) -> str:
    """Wrap a bare policy expression in the required ``async def policy(g)`` form."""
    text = source.strip()
    if not text:
        return source
    try:
        tree = ast.parse(text, mode="exec")
    except SyntaxError:
        return source
    if any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in tree.body
    ):
        return source
    if not tree.body:
        return source
    if len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr):
        expression = tree.body[0].value
        if isinstance(expression, ast.Await):
            body = f"return {text}"
        elif isinstance(expression, ast.Call):
            method = (
                expression.func.attr
                if isinstance(expression.func, ast.Attribute)
                and isinstance(expression.func.value, ast.Name)
                and expression.func.value.id == "g"
                else None
            )
            if method and inspect.iscoroutinefunction(getattr(GameAPI, method, None)):
                body = f"return await {text}"
            else:
                body = f"return {text}"
        else:
            body = f"return {text}"
        return f"async def policy(g):\n    {body}\n"
    has_g_call = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "g"
        for node in ast.walk(tree)
    )
    if not has_g_call or any(isinstance(node, ast.ClassDef) for node in tree.body):
        return source
    indented = "\n".join(
        f"    {line}" if line.strip() else "" for line in text.splitlines()
    )
    candidate = f"async def policy(g):\n{indented}\n"
    try:
        ast.parse(candidate)
    except SyntaxError:
        return source
    return candidate


def parse_decision(
    text: str,
    *,
    last_policy: dict | None = None,
    existing_work_plan: dict | None = None,
) -> AgentDecision:
    data = extract_json_object(text)
    known_actions = {
        "query_journal",
        "inspect_policy",
        "inspect_skill",
        "run_policy",
        "revise_policy",
        "run_skill",
        "finish",
    }
    if "action" not in data and isinstance(data.get("command"), str):
        command = data["command"].strip()
        if command in known_actions:
            data = {
                "action": command,
                **{key: value for key, value in data.items() if key != "command"},
            }
    if "action" not in data and isinstance(data.get("policy"), str):
        data = {
            "action": "run_policy",
            **data,
        }
        if not isinstance(data.get("intent"), str) or not data["intent"].strip():
            data["intent"] = "Run policy"
    if "action" not in data:
        wrapped_actions = [key for key in data if key in known_actions]
        if len(wrapped_actions) == 1:
            wrapped_action = wrapped_actions[0]
            payload = data[wrapped_action]
            remainder = {key: value for key, value in data.items() if key != wrapped_action}
            if isinstance(payload, dict):
                data = {"action": wrapped_action, **payload, **remainder}
            elif isinstance(payload, str) and wrapped_action == "run_policy":
                data = {"action": "run_policy", "policy": payload, **remainder}
            elif isinstance(payload, str) and wrapped_action == "finish":
                data = {"action": "finish", "summary": payload, **remainder}
    if "action" not in data and isinstance(data.get("policy"), dict):
        nested = data["policy"]
        expression = nested.get("action") or nested.get("code") or nested.get("policy")
        if isinstance(expression, str):
            expression = expression.strip()
            if expression and "\n" not in expression and ";" not in expression:
                body = None
                if expression.startswith("await "):
                    try:
                        ast.parse(expression, mode="exec")
                    except SyntaxError:
                        pass
                    else:
                        body = f"return {expression}"
                else:
                    try:
                        ast.parse(expression, mode="eval")
                    except SyntaxError:
                        pass
                    else:
                        body = f"return await ({expression})"
                if body is not None:
                    repaired = {key: value for key, value in data.items() if key != "policy"}
                    for field in ("plan", "expectation", "params", "timeout", "work_plan"):
                        if field in nested and field not in repaired:
                            repaired[field] = nested[field]
                    repaired.update(
                        {
                            "action": "run_policy",
                            "intent": str(
                                nested.get("intent") or data.get("intent") or "Run policy"
                            ),
                            "policy": f"async def policy(g):\n    {body}\n",
                        }
                    )
                    data = repaired
    if str(data.get("action") or "").lower() == "move_to":
        target = data.get("target") if isinstance(data.get("target"), dict) else data
        coordinates = [target.get(axis) for axis in ("x", "y", "z")]
        if all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in coordinates
        ):
            policy = (
                "async def policy(g):\n"
                f"    return await g.move_to({float(coordinates[0]):g}, "
                f"{float(coordinates[1]):g}, {float(coordinates[2]):g})\n"
            )
            data = {
                **data,
                "action": "run_policy",
                "intent": str(data.get("intent") or "Move to observed coordinates"),
                "policy": policy,
            }
            data.pop("target", None)
    if (
        "action" not in data
        and isinstance(data.get("name"), str)
        and isinstance(data.get("description"), str)
        and "policy" not in data
    ):
        raise DecisionError(
            "The reply looks like a bare skill description, not an agent decision. To save "
            "a skill, return run_policy with policy source and a save_skill object; otherwise "
            "return a valid top-level action such as run_policy, run_skill, inspect_skill, "
            "query_journal or finish."
        )
    if "action" not in data and isinstance(data.get("source"), str):
        raise DecisionError(
            "The reply looks like a policy inspection/status object, not an agent decision. "
            "Return a valid top-level action; to execute code, use "
            "{\"action\":\"run_policy\",\"intent\":\"...\",\"policy\":\"async def policy(g):...\"}."
        )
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

    if action == "inspect_policy":
        offset = data.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise DecisionError("inspect_policy offset must be a nonnegative integer")
        return AgentDecision(action="inspect_policy", query={"offset": offset})

    if action == "finish":
        return AgentDecision(action="finish", summary=str(data.get("summary", ""))[:2000])

    if isinstance(action, str) and action in METHODS:
        raise DecisionError(
            f"{action!r} is a GameAPI method, not a top-level agent action. Return "
            "{\"action\":\"run_policy\",\"intent\":\"...\",\"policy\":"
            "\"async def policy(g):\\n    ...\"} and call "
            f"g.{action}(...) inside the policy."
        )
    if action not in ("run_policy", "run_skill", "revise_policy"):
        raise DecisionError(
            "top-level action must be query_journal, inspect_policy, inspect_skill, "
            "run_policy, revise_policy, run_skill or finish. For code, return "
            "{\"action\":\"run_policy\",\"intent\":\"...\",\"policy\":"
            "\"async def policy(g):\\n    ...\"}; do not return a nested policy object."
        )
    revises_turn = None
    if action == "revise_policy":
        data["policy"] = _revise_source(last_policy, data)
        revises_turn = data["turn"]
        execution = last_policy["report"].get("execution") or {}
        if execution.get("params") is not None:
            data.setdefault("params", execution["params"])
        if execution.get("timeout") is not None:
            data.setdefault("timeout", execution["timeout"])
    plan = data.get("plan", [])
    if not isinstance(plan, list) or any(not isinstance(step, str) for step in plan):
        raise DecisionError("plan must be a list of strings")
    params = data.get("params", {})
    if not isinstance(params, dict):
        raise DecisionError("params must be an object")
    work_plan = parse_work_plan(data.get("work_plan"), existing=existing_work_plan)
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
        if (
            isinstance(kind, str)
            and isinstance(memory_text, str)
            and not _memory_text_is_placeholder(memory_text)
        ):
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
            work_plan=work_plan,
        )

    if action == "run_policy" and not data.get("policy") and isinstance(
        data.get("source"), str
    ):
        data["policy"] = data["source"]
    policy = data.get("policy")
    if not isinstance(policy, str) or not policy.strip():
        raise DecisionError("run_policy requires non-empty policy source")
    policy = _normalize_policy_source(
        _repair_unterminated_apostrophe_strings(policy)
    )
    try:
        policy_tree = ast.parse(policy)
    except SyntaxError as exc:
        looks_like_code = any(
            marker in policy for marker in ("def ", "async ", "g.", "=", ":", "(", "\n")
        )
        if not looks_like_code:
            raise DecisionError(
                "run_policy.policy must contain Python source, not a natural-language "
                "description. Put the description in intent/plan and provide "
                "`async def policy(g): ...` code in policy."
            ) from None
        raise DecisionError(
            f"run_policy.policy is not valid Python (line {exc.lineno}: {exc.msg}). "
            "Return valid `async def policy(g):` source."
        ) from None
    if not any(
        isinstance(node, ast.AsyncFunctionDef) and node.name == "policy"
        for node in policy_tree.body
    ):
        if any(
            isinstance(node, ast.FunctionDef) and node.name == "policy"
            for node in policy_tree.body
        ):
            raise DecisionError(
                "the policy function must be async: use `async def policy(g): ...`"
            )
        raise DecisionError("the policy must define `async def policy(g, ...)`")
    if len(policy) > MAX_POLICY_SOURCE_CHARS:
        raise DecisionError("policy source exceeds the size limit")
    save_skill = None
    save_skill_error = None
    raw_skill = data.get("save_skill")
    if raw_skill is not None:
        if not isinstance(raw_skill, dict):
            save_skill_error = "save_skill must be an object"
        else:
            parameters = raw_skill.get("parameters", [])
            if not isinstance(parameters, list) or any(
                not isinstance(item, str) for item in parameters
            ):
                save_skill_error = "save_skill.parameters must be a list of strings"
            else:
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
                    save_skill_error = str(exc)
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
        save_skill_error=save_skill_error,
        revises_turn=revises_turn,
        work_plan=work_plan,
    )


def parse_long_term_reflection(
    text: str,
    *,
    max_memory_updates: int = 12,
    existing_work_plan: dict | None = None,
) -> AgentDecision | LongTermReflection:
    """Parse one reflection model reply without allowing it to execute a policy."""
    data = extract_json_object(text)
    action = data.get("action")
    if action in ("query_journal", "inspect_skill"):
        return parse_decision(text, existing_work_plan=existing_work_plan)
    if action != "save_reflection":
        raise DecisionError(
            "long-term reasoning action must be query_journal, inspect_skill or save_reflection"
        )

    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise DecisionError("save_reflection requires a non-empty summary")
    summary = summary.strip()[:2000]
    diagnosis = data.get("diagnosis", "")
    if not isinstance(diagnosis, str):
        raise DecisionError("save_reflection diagnosis must be a string")
    next_test = data.get("next_test", "")
    if not isinstance(next_test, str):
        raise DecisionError("save_reflection next_test must be a string")
    raw_updates = data.get("memory_updates", [])
    if not isinstance(raw_updates, list):
        raise DecisionError("memory_updates must be a list")
    updates = []
    for raw in raw_updates[: max(0, int(max_memory_updates))]:
        if not isinstance(raw, dict):
            continue
        kind, memory_text = raw.get("kind"), raw.get("text")
        if (
            isinstance(kind, str)
            and isinstance(memory_text, str)
            and memory_text.strip()
            and not _memory_text_is_placeholder(memory_text)
        ):
            updates.append(
                MemoryUpdate(
                    kind=kind.strip().lower(),
                    text=memory_text.strip()[:1000],
                )
            )

    raw_strategy = data.get("strategy")
    strategy = None
    if raw_strategy is not None:
        if not isinstance(raw_strategy, dict):
            raise DecisionError("save_reflection strategy must be an object")
        strategy = {}
        if "intent" in raw_strategy:
            intent = raw_strategy["intent"]
            if not isinstance(intent, str):
                raise DecisionError("save_reflection strategy.intent must be a string")
            strategy["intent"] = intent[:1000]
        if "plan" in raw_strategy:
            plan = raw_strategy["plan"]
            if not isinstance(plan, list) or any(not isinstance(step, str) for step in plan):
                raise DecisionError("save_reflection strategy.plan must be a list of strings")
            strategy["plan"] = [step[:500] for step in plan[:20]]
        if "expectation" in raw_strategy:
            expectation = raw_strategy["expectation"]
            if not isinstance(expectation, str):
                raise DecisionError("save_reflection strategy.expectation must be a string")
            strategy["expectation"] = expectation[:1000]
        if not strategy:
            strategy = None

    work_plan = parse_work_plan(data.get("work_plan"), existing=existing_work_plan)

    return LongTermReflection(
        summary=summary,
        diagnosis=diagnosis.strip()[:1000] or summary,
        next_test=next_test.strip()[:600],
        memory_updates=tuple(updates),
        strategy=strategy,
        work_plan=work_plan,
    )


def _clip_text(value: object, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _normalize_next_test(value: object) -> str:
    return " ".join(str(value or "").casefold().split()).strip(" .!?;:")


_NEXT_TEST_FILLER = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "then",
        "this",
        "to",
        "with",
    }
)


def _next_test_is_repeat(
    previous: object, current: object, *, progress_since: bool = False
) -> bool:
    """Detect exact, extended or closely paraphrased repeated reflection tests."""
    before = _normalize_next_test(previous)
    after = _normalize_next_test(current)
    if not before or not after:
        return False
    if before == after:
        return True
    if len(before) >= 20 and len(after) >= 20 and (before in after or after in before):
        return True
    before_tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", before)
        if token not in _NEXT_TEST_FILLER
    }
    after_tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", after)
        if token not in _NEXT_TEST_FILLER
    }
    if len(before_tokens) < 3 or len(after_tokens) < 3:
        return False
    similarity = len(before_tokens & after_tokens) / len(before_tokens | after_tokens)
    return similarity >= (0.9 if progress_since else 0.8)


def _fresh_quest_offers(context: dict) -> list[int]:
    """Return offered quest ids that are not already in this client's quest log."""
    if not isinstance(context, dict):
        return []
    current_state = context.get("current_state")
    current_state = current_state if isinstance(current_state, dict) else {}
    situation = context.get("situation")
    situation = situation if isinstance(situation, dict) else {}
    dialog = current_state.get("dialog") or situation.get("dialog")
    offered_ids: list[int] = []
    for raw in (
        current_state.get("current_quest_offers")
        or situation.get("current_quest_offers")
        or []
    ):
        if isinstance(raw, int) and not isinstance(raw, bool):
            offered_ids.append(raw)
    offered_ids.extend(_quest_offer_ids(dialog))
    offered_ids = list(dict.fromkeys(offered_ids))
    active_ids: set[int] = set()
    for raw in (current_state.get("quest_log") or {}):
        with contextlib.suppress(TypeError, ValueError):
            active_ids.add(int(raw))
    return [quest_id for quest_id in offered_ids if quest_id not in active_ids]


def _reflection_rejection_options(context: dict) -> list[str]:
    """List concrete next-test options from this client's current observations."""
    if not isinstance(context, dict):
        return []
    options: list[str] = []
    seen: set[str] = set()

    def add(option: str) -> None:
        if option and option not in seen:
            seen.add(option)
            options.append(option)

    def coordinates(value: object) -> tuple[float, float, float] | None:
        if not isinstance(value, dict):
            return None
        raw = [value.get(axis) for axis in ("x", "y", "z")]
        if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in raw):
            return None
        return float(raw[0]), float(raw[1]), float(raw[2])

    def point_text(point: tuple[float, float, float]) -> str:
        return ", ".join(f"{value:g}" for value in point)

    brief = context.get("decision_brief")
    brief = brief if isinstance(brief, dict) else {}
    current_state = context.get("current_state")
    current_state = current_state if isinstance(current_state, dict) else {}
    me = current_state.get("me") if isinstance(current_state.get("me"), dict) else {}
    current_point = coordinates(me.get("position"))
    current_giver = context.get("last_quest_giver")
    current_giver = current_giver if isinstance(current_giver, dict) else {}
    fresh_offers = _fresh_quest_offers(context)
    if fresh_offers:
        giver_name = str(current_giver.get("name") or "the open dialog giver")
        add(
            f"accept fresh quest offer(s) {fresh_offers} from the open dialog: resolve the "
            f"giver with g.nearest(name={giver_name!r}, radius=150), then call "
            f"g.accept_quest(npc, {fresh_offers[0]})"
        )
    for key in ("preferred_heading", "safe_explore_heading"):
        heading = brief.get(key)
        if isinstance(heading, str) and heading in _COMPASS_HEADINGS:
            add(f"g.explore('{heading}', 120, stop_on_discovery=True)")

    if current_giver.get("available") is True:
        point = coordinates(current_giver)
        already_there = (
            point is not None
            and current_point is not None
            and math.dist(point, current_point) <= 10.0
        )
        name = str(current_giver.get("name") or "last observed quest giver")
        if already_there and not fresh_offers:
            add(
                f"talk to the nearby last observed quest giver {name!r} without moving: "
                f"npc = g.nearest(name={name!r}, radius=150); if npc is not None: "
                "await g.talk_to(npc), then inspect the dialog for quest offers"
            )
        elif point is not None and not already_there:
            add(
                f"g.move_to({point_text(point)}) to last observed quest giver {name!r}, "
                "then refresh with g.nearest and talk_to them"
            )
    for key in ("suggested_search_waypoint", "suggested_target_waypoint"):
        waypoint = brief.get(key)
        if not isinstance(waypoint, dict):
            continue
        point = coordinates(waypoint)
        if point is None:
            continue
        name = str(waypoint.get("name") or "observed waypoint")
        add(f"g.move_to({point_text(point)}) to observed {name!r} and re-check g.nearby")

    matches = brief.get("observed_creature_matches")
    if isinstance(matches, list):
        names = list(
            dict.fromkeys(
                str(match.get("name"))
                for match in matches
                if isinstance(match, dict) and match.get("name")
            )
        )[:3]
        if names:
            add("search for observed quest creature(s): " + ", ".join(names))
    return options[:6]


def _reflection_repeat_repair(
    context: dict, previous_next_test: str, proposed_next_test: str
) -> str | None:
    """Turn a repeated move-to-giver test into the immediate observed interaction."""
    fresh_offers = _fresh_quest_offers(context)
    if fresh_offers:
        return (
            f"Accept fresh quest offer(s) {fresh_offers} from the open dialog, then verify "
            "g.quest_log."
        )
    current_giver = context.get("last_quest_giver")
    if not isinstance(current_giver, dict) or current_giver.get("available") is not True:
        return None
    current_state = context.get("current_state")
    current_state = current_state if isinstance(current_state, dict) else {}
    me = current_state.get("me") if isinstance(current_state.get("me"), dict) else {}
    position = me.get("position")
    if not isinstance(position, dict):
        return None
    coords = []
    for value in (
        position.get("x"),
        position.get("y"),
        position.get("z"),
        current_giver.get("x"),
        current_giver.get("y"),
        current_giver.get("z"),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        coords.append(float(value))
    if math.dist(coords[:3], coords[3:]) > 10.0:
        return None
    name = str(current_giver.get("name") or "last observed quest giver")
    combined = f"{previous_next_test} {proposed_next_test}".casefold()
    if not (
        name.casefold() in combined
        or "quest giver" in combined
        or "talk to" in combined
        or "speak with" in combined
    ):
        return None
    return (
        f"Talk to the nearby last observed quest giver {name!r} without moving, inspect the "
        "dialog, and accept any offered quest not already in g.quest_log."
    )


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


def _recent_route_points(events: list[dict], map_id: int | None, *, limit: int = 32) -> list[dict]:
    """Project this client's recent movement into a bounded chronological route."""
    if map_id is None or limit <= 0:
        return []
    current_map = map_id
    last_cell = None
    route = []
    for event in events:
        kind = event.get("kind")
        if kind in ("entered_world", "teleported"):
            current_map = event.get("map")
            last_cell = None
        elif kind not in ("move_finished", "move_sample", "move_interrupted", "move_cancelled"):
            continue
        if current_map != map_id:
            continue
        position = event.get("position")
        if not isinstance(position, dict) or not all(
            isinstance(position.get(axis), (int, float)) for axis in ("x", "y", "z")
        ):
            continue
        x, y, z = (float(position[axis]) for axis in ("x", "y", "z"))
        if not all(math.isfinite(value) for value in (x, y, z)):
            continue
        cell = (round(x / 8), round(y / 8))
        if cell == last_cell:
            continue
        last_cell = cell
        route.append(
            {
                "map": map_id,
                "x": round(x, 2),
                "y": round(y, 2),
                "z": round(z, 2),
                "t": event.get("t"),
            }
        )
    return route[-limit:]


def _policy_succeeded(report: dict) -> bool:
    if report.get("reason") != "finished" or report.get("failed_actions"):
        return False
    result = report.get("result")
    code = ""
    if isinstance(result, dict):
        code = str(result.get("result") or result.get("status") or "").lower()
    if code in (
        "needs_replan",
        "replan",
        "blocked",
        "failed",
        "no_path",
        "target_not_observed",
        "no_targets_found",
        "no_search_destination",
        "searched_waypoint",
        "live_target_lost",
    ):
        return False
    return (report.get("progress") or {}).get("changed") is True and not (
        isinstance(result, dict) and result.get("kind") == "offer_reward"
    )


def _policy_result_code(report: dict) -> str:
    result = report.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            return result.strip().lower()
    if isinstance(result, dict):
        return str(result.get("result") or result.get("status") or "").strip().lower()
    return ""


def _policy_can_continue_movement(source: str | None) -> bool:
    """Whether replaying this policy is safe for an idempotent live-state loop."""
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr in NON_REPEATABLE_POLICY_ACTIONS
        ):
            return False
    return True


def _policy_expects_combat(source: str | None) -> bool:
    """Whether a policy is designed to attack, cast, loot, or handle attackers."""
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    combat_methods = {
        "attack",
        "cast",
        "loot",
        "loot_item",
        "stop_attack",
        "target",
        "use_item",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "g"
            ):
                if func.attr in combat_methods:
                    return True
                if func.attr in ("nearby", "nearest") and any(
                    keyword.arg == "recent_attacker" for keyword in node.keywords
                ):
                    return True
                if func.attr in ("move_to", "move_heading", "explore"):
                    for keyword in node.keywords:
                        if (
                            keyword.arg == "stop_on_attack"
                            and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is True
                        ):
                            return True
                if (
                    func.attr == "get"
                    and isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "g"
                    and func.value.attr == "me"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in ("attackers", "attacking")
                ):
                    return True
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "g"
            and node.attr in ("attackers", "attacking")
        ):
            return True
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "g"
            and node.value.attr == "me"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value in ("attackers", "attacking")
        ):
            return True
    return False


def _policy_has_combat_handling(source: str | None) -> bool:
    """Whether a policy both fights and explicitly handles incoming attacks."""
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    has_combat_action = False
    handles_attack = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "g"
            ):
                if func.attr in (
                    "attack",
                    "cast",
                    "loot",
                    "loot_item",
                    "stop_attack",
                    "use_item",
                ):
                    has_combat_action = True
                if func.attr in ("move_to", "move_heading", "explore"):
                    for keyword in node.keywords:
                        if (
                            keyword.arg == "stop_on_attack"
                            and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is True
                        ):
                            handles_attack = True
                if func.attr in ("nearby", "nearest") and any(
                    keyword.arg == "recent_attacker" for keyword in node.keywords
                ):
                    handles_attack = True
                if (
                    func.attr == "get"
                    and isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "g"
                    and func.value.attr == "me"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "attackers"
                ):
                    handles_attack = True
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "g"
            and node.attr == "attackers"
        ):
            handles_attack = True
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "g"
            and node.value.attr == "me"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "attackers"
        ):
            handles_attack = True
    return has_combat_action and handles_attack


def _policy_uses_movement(source: str | None) -> bool:
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "g"
        and node.func.attr in ("move_to", "move_heading", "explore")
        for node in ast.walk(tree)
    )


def _policy_moves_through_attacks(source: str | None) -> bool:
    """Whether a policy uses movement without asking the route to stop on attack."""
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    moved = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr in ("move_to", "move_heading", "explore")
        ):
            continue
        moved = True
        stop_node = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "stop_on_attack"),
            None,
        )
        positional_index = {"move_to": 3, "explore": 3, "move_heading": 2}[func.attr]
        if stop_node is None and len(node.args) > positional_index:
            stop_node = node.args[positional_index]
        if (
            isinstance(stop_node, ast.Constant)
            and stop_node.value is True
        ):
            return False
    return moved


def _policy_checks_attackers(source: str | None) -> bool:
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "g"
                and func.attr in ("nearby", "nearest")
                and any(keyword.arg == "recent_attacker" for keyword in node.keywords)
            ):
                return True
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "g"
                and func.value.attr == "me"
                and func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "attackers"
            ):
                return True
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "g"
            and node.value.attr == "me"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "attackers"
        ):
            return True
    return False


def _dangerous_route_without_combat_handling(
    source: str | None, brief: dict | None
) -> bool:
    """Reject a movement policy that ignores observed recent danger."""
    if (
        not isinstance(source, str)
        or not source.strip()
        or not isinstance(brief, dict)
        or not brief.get("attack_awareness_required")
        or not _policy_uses_movement(source)
    ):
        return False
    return not (_policy_checks_attackers(source) or _policy_has_combat_handling(source))


def _unknown_policy_api_conflict(source: str) -> str | None:
    """Return the first nonexistent g.<name> reference in a policy, if any."""
    if not isinstance(source, str) or not source.strip():
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    allowed = set(METHODS) | set(SNAPSHOTS) | {"time_remaining"}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "g"
            and not node.attr.startswith("_")
            and node.attr not in allowed
        ):
            return node.attr
    return None


def _policy_async_contract_conflict(source: str) -> dict | None:
    """Detect missing awaits on async actions and accidental awaits on sync calls."""
    if not isinstance(source, str) or not source.strip():
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    async_methods = {
        name
        for name in METHODS
        if inspect.iscoroutinefunction(getattr(GameAPI, name, None))
    }
    sync_methods = set(METHODS) - async_methods
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def scheduled_async_call(parent: ast.AST | None) -> bool:
        if not isinstance(parent, ast.Call):
            return False
        function = parent.func
        name = ""
        if (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "asyncio"
        ):
            name = function.attr
        elif isinstance(function, ast.Name):
            name = function.id
        return name in {
            "gather",
            "wait_for",
            "create_task",
            "ensure_future",
            "shield",
            "wait",
        }

    missing: list[str] = []
    unexpected: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if not (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "g"
        ):
            continue
        name = function.attr
        parent = parents.get(node)
        if name in async_methods:
            if isinstance(parent, ast.Await) or scheduled_async_call(parent):
                continue
            if name not in missing:
                missing.append(name)
        elif (
            name in sync_methods
            and isinstance(parent, ast.Await)
            and name not in unexpected
        ):
            unexpected.append(name)
    if not missing and not unexpected:
        return None
    return {"missing_await": missing, "unexpected_await": unexpected}


def _false_hostility_policy_conflict(
    source: str | None,
    *,
    active_attackers: bool = False,
    recent_attackers: bool = False,
) -> str | None:
    """Reject a policy that turns nearby units into threats with no observed attacks."""
    if (
        active_attackers
        or recent_attackers
        or not isinstance(source, str)
        or not source.strip()
    ):
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    if _policy_expects_combat(source):
        return None
    uses_npc_flags = False
    uses_generic_nearby = False
    uses_observed_threat = False
    hostility_reason = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "g"
                and func.attr in ("nearby", "nearest")
            ):
                keywords = {
                    keyword.arg: keyword.value
                    for keyword in node.keywords
                    if keyword.arg is not None
                }
                if "npc_flags" in keywords:
                    uses_npc_flags = True
                if "recent_attacker" in keywords:
                    uses_observed_threat = True
                if not any(key in keywords for key in ("name", "entry", "quest_marker")):
                    uses_generic_nearby = True
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "g"
            and node.value.attr == "me"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value in ("attackers", "attacking")
        ):
            uses_observed_threat = True
        elif isinstance(node, ast.Attribute) and node.attr == "npc_flags":
            uses_npc_flags = True
        elif isinstance(node, ast.Name) and hostility_reason is None:
            lowered = node.id.casefold()
            if any(marker in lowered for marker in ("hostile", "enemy", "enemies")):
                hostility_reason = node.id
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value == "npc_flags":
                uses_npc_flags = True
            if node.value == "recent_attacker":
                uses_observed_threat = True
            lowered = node.value.casefold()
            if hostility_reason is None and any(
                marker in lowered for marker in ("hostile", "enemy", "enemies")
            ):
                hostility_reason = node.value
    if (uses_generic_nearby or uses_npc_flags) and hostility_reason and not uses_observed_threat:
        return hostility_reason
    return None


def _false_turn_in_claim_conflict(
    source: str | None, active_quests: list[dict] | None
) -> str | None:
    """Reject a turn-in claim that never calls the quest/reward actions."""
    if not isinstance(source, str) or not source.strip():
        return None
    if not any(
        isinstance(quest, dict) and quest.get("complete") is True
        for quest in (active_quests or [])
    ):
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    claimed = None
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            normalized = node.value.strip().casefold()
            if normalized in (
                "quest_turned_in",
                "turned_in",
                "quest_completed",
                "turn_in_complete",
            ):
                claimed = node.value
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "g"
            ):
                called.add(func.attr)
    if claimed and not ({"complete_quest", "request_reward", "choose_reward"} & called):
        return claimed
    return None


def _inventory_full_unhandled_conflict(
    source: str | None, last_report: dict | None
) -> str | None:
    """Reject retrying a reward when the prior attempt already reported a full bag."""
    if not isinstance(source, str) or not source.strip() or not isinstance(last_report, dict):
        return None
    result = _result_object(last_report.get("result")) or {}
    inventory_full = str(result.get("reason") or "").casefold() == "inventory_full" or any(
        isinstance(failure, dict)
        and str(failure.get("reason") or "").casefold() == "inventory_full"
        for failure in (last_report.get("failed_actions") or [])
    )
    if not inventory_full:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    called: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
        ):
            called.add(func.attr)
    if "choose_reward" in called and not (
        {"destroy_item", "sell_item", "use_item"} & called
    ):
        return "choose_reward_without_slot_cleanup"
    return None


def _inventory_cleanup_satisfied_conflict(
    source: str | None, brief: dict | None
) -> str | None:
    """Reject destructive cleanup once live bag space proves the step is done."""
    if (
        not isinstance(source, str)
        or not source.strip()
        or not isinstance(brief, dict)
        or not brief.get("inventory_cleanup_satisfied")
        or brief.get("inventory_full")
    ):
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr == "destroy_item"
        ):
            return "destroy_item"
    return None


def _repair_funding_unhandled_conflict(
    source: str | None,
    last_report: dict | None,
    current_money: int | None,
    *,
    recent_reports: list[dict] | None = None,
) -> dict | None:
    """Reject a repair retry that has not earned any coin since no_repair_update."""
    if not isinstance(source, str) or not source.strip():
        return None
    repair_report = None
    for report in [last_report, *reversed(recent_reports or [])]:
        if not isinstance(report, dict):
            continue
        result = _result_object(report.get("result")) or {}
        result_code = str(result.get("result") or "")
        failed_repair = any(
            isinstance(failure, dict)
            and failure.get("action") in ("repair_item", "repair_items")
            for failure in (report.get("failed_actions") or [])
        )
        if failed_repair or result_code in (
            "repaired",
            "partial",
            "already_repaired",
            "nothing_to_repair",
        ):
            repair_report = report
            break
    if repair_report is None:
        return None
    failures = [
        failure
        for failure in (repair_report.get("failed_actions") or [])
        if isinstance(failure, dict)
        and failure.get("action") in ("repair_item", "repair_items")
        and str(failure.get("reason") or "").casefold() == "no_repair_update"
    ]
    if not failures:
        return None
    failure = failures[-1]
    previous_money = failure.get("money")
    if (
        isinstance(previous_money, (int, float))
        and isinstance(current_money, (int, float))
        and float(current_money) > float(previous_money)
    ):
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    repair_lines = []
    funding_lines = []
    funding_methods = {
        "sell_item",
        "loot_money",
        "take_mail_money",
        "complete_quest",
        "request_reward",
        "choose_reward",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
        ):
            continue
        if func.attr in ("repair_item", "repair_items"):
            repair_lines.append(node.lineno)
        elif func.attr in funding_methods:
            funding_lines.append(node.lineno)
    if not repair_lines or any(line < min(repair_lines) for line in funding_lines):
        return None
    return {
        "previous_money": previous_money,
        "current_money": current_money,
        "remaining_count": failure.get("remaining_count"),
    }


def _death_zone_policy_conflict(
    source: str,
    hazards: list[dict],
    *,
    map_id: int | None,
    current_position: tuple[float, float, float] | None,
    radius_yards: float,
) -> dict | None:
    """Find a literal g.move_to destination inside a recorded death area."""
    if not isinstance(source, str) or not source.strip() or not hazards:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    unresolved = object()

    def resolve(node: ast.AST, env: dict[str, object]) -> object:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return env.get(node.id, unresolved)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            value = resolve(node.operand, env)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return -value if isinstance(node.op, ast.USub) else value
            return unresolved
        if isinstance(node, (ast.Tuple, ast.List)):
            values = [resolve(item, env) for item in node.elts]
            return values if all(item is not unresolved for item in values) else unresolved
        if isinstance(node, ast.Dict):
            resolved = {}
            for key_node, value_node in zip(node.keys, node.values, strict=False):
                if key_node is None:
                    return unresolved
                key = resolve(key_node, env)
                value = resolve(value_node, env)
                if key is unresolved or value is unresolved:
                    return unresolved
                resolved[key] = value
            return resolved
        if isinstance(node, ast.Subscript):
            container = resolve(node.value, env)
            index = resolve(node.slice, env)
            if container is unresolved or index is unresolved:
                return unresolved
            try:
                return container[index]
            except (KeyError, IndexError, TypeError):
                return unresolved
        return unresolved

    conflict: dict | None = None

    def known_bool(node: ast.AST | None) -> bool | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            value = known_bool(node.operand)
            return None if value is None else not value
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "g"
            and node.value.attr == "me"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "dead"
        ):
            # This pre-execution guard is only called while the character is alive.
            return False
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left = known_bool(node.left)
            right = known_bool(node.comparators[0])
            if left is not None and right is not None:
                if isinstance(node.ops[0], (ast.Eq, ast.Is)):
                    return left == right
                if isinstance(node.ops[0], (ast.NotEq, ast.IsNot)):
                    return left != right
        if isinstance(node, ast.BoolOp):
            values = [known_bool(value) for value in node.values]
            if isinstance(node.op, ast.And):
                if any(value is False for value in values):
                    return False
                if all(value is True for value in values):
                    return True
            if isinstance(node.op, ast.Or):
                if any(value is True for value in values):
                    return True
                if all(value is False for value in values):
                    return False
        return None

    def check_call(node: ast.Call, env: dict[str, object]) -> None:
        nonlocal conflict
        if conflict is not None:
            return
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr == "move_to"
        ):
            return
        values = []
        for index, axis in enumerate(("x", "y", "z")):
            if index < len(node.args):
                values.append(resolve(node.args[index], env))
                continue
            keyword = next(
                (item.value for item in node.keywords if item.arg == axis), None
            )
            values.append(resolve(keyword, env) if keyword is not None else unresolved)
        if any(
            value is unresolved
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            for value in values
        ):
            return
        destination = tuple(float(value) for value in values)
        for hazard in hazards:
            if not isinstance(hazard, dict):
                continue
            if hazard.get("map") not in (None, map_id):
                continue
            position = hazard.get("position")
            if not isinstance(position, list) or len(position) < 3:
                continue
            try:
                death_point = tuple(float(value) for value in position[:3])
            except (TypeError, ValueError):
                continue
            hazard_radius = max(
                float(radius_yards),
                float(hazard.get("radius_yards") or 0.0),
            )
            distance = math.dist(destination, death_point)
            if distance > hazard_radius:
                continue
            if current_position is not None and distance >= math.dist(
                current_position, death_point
            ):
                continue
            conflict = {
                "destination": [round(value, 1) for value in destination],
                "recent_death_position": [round(value, 1) for value in death_point],
                "distance_yards": round(distance, 1),
                "death_count": int(hazard.get("death_count") or len(hazards)),
            }
            return

    def visit_expr(node: ast.AST | None, env: dict[str, object]) -> None:
        if node is None or conflict is not None:
            return
        if isinstance(node, ast.Call):
            check_call(node, env)
            if conflict is not None:
                return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                visit_expr(child, env)

    def assign(target: ast.AST, value_node: ast.AST, env: dict[str, object]) -> None:
        if isinstance(target, ast.Name):
            value = resolve(value_node, env)
            if value is unresolved:
                env.pop(target.id, None)
            else:
                env[target.id] = value

    def visit_statements(statements: list[ast.stmt], env: dict[str, object]) -> None:
        for statement in statements:
            if conflict is not None:
                return
            if isinstance(statement, ast.Assign):
                visit_expr(statement.value, env)
                for target in statement.targets:
                    assign(target, statement.value, env)
            elif isinstance(statement, ast.AnnAssign):
                visit_expr(statement.value, env)
                assign(statement.target, statement.value, env)
            elif isinstance(statement, ast.If):
                visit_expr(statement.test, env)
                condition = known_bool(statement.test)
                if condition is False:
                    visit_statements(statement.orelse, dict(env))
                elif condition is True:
                    visit_statements(statement.body, dict(env))
                else:
                    visit_statements(statement.body, dict(env))
                    visit_statements(statement.orelse, dict(env))
            elif isinstance(statement, (ast.For, ast.While)):
                for child in ast.iter_child_nodes(statement):
                    if isinstance(child, ast.expr):
                        visit_expr(child, env)
                branch = dict(env)
                visit_statements(statement.body, branch)
                visit_statements(getattr(statement, "orelse", []), dict(env))
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit_statements(statement.body, {})
            elif isinstance(statement, (ast.Try, ast.With, ast.AsyncWith)):
                visit_statements(getattr(statement, "body", []), env)
            else:
                for child in ast.iter_child_nodes(statement):
                    if isinstance(child, ast.expr):
                        visit_expr(child, env)

    visit_statements(tree.body, {})
    return conflict


def _memory_updates_grounded(report: dict, succeeded: bool) -> bool:
    """Only persist policy memories after an observed outcome or clean observation."""
    if succeeded:
        return True
    if report.get("reason") != "finished" or report.get("failed_actions"):
        return False
    result = report.get("result")
    if isinstance(result, list):
        return True
    if isinstance(result, str):
        return bool(result.strip())
    if not isinstance(result, dict):
        return False
    code = str(result.get("result") or result.get("status") or "").strip().lower()
    if code in (
        "ok",
        "observed",
        "opened",
        "read",
        "sent",
        "listed",
        "checked",
        "accepted",
        "completed",
    ):
        return True
    return result.get("kind") in (
        "gossip",
        "quest_list",
        "quest_details",
        "request_items",
        "offer_reward",
    )


def _skill_outcome_reason(report: dict) -> str:
    result = report.get("result")
    if isinstance(result, dict) and result.get("kind") == "offer_reward":
        return "reward_offer_pending"
    if isinstance(result, dict) and isinstance(result.get("reason"), str):
        return result["reason"]
    if report.get("reason") == "finished" and report.get("failed_actions"):
        return str(report["failed_actions"][-1].get("reason", "failed"))
    if report.get("reason") == "finished" and not (report.get("progress") or {}).get("changed"):
        return "no_observed_progress"
    return str(report.get("reason", "unknown"))


def _policy_replan_reason(report: dict | None, *, quest_log: dict | None = None) -> str | None:
    """Return why a policy needs plan repair or made no progress on a blocked action."""
    if not isinstance(report, dict):
        return None
    result = report.get("result")
    progress = report.get("progress") if isinstance(report.get("progress"), dict) else {}
    if isinstance(result, dict):
        code = str(result.get("result") or result.get("status") or "").strip().lower()
        if code in ("needs_replan", "replan", "blocked") or result.get("replan") is True:
            reason = result.get("reason") or result.get("detail") or code or "replan requested"
            return _clip_text(str(reason), 240)
        if code in ("target_found", "target_observed") and result.get("target") is not None:
            return "target observed but not engaged"
        if progress.get("changed") is False:
            reason = str(result.get("reason") or "").lower()
            if code == "already_in_log" or reason == "already_in_log":
                return (
                    "quest is already in g.quest_log; advance its live objective instead of "
                    "accepting it again"
                )
            if code in (
                "quest_already_accepted",
                "already_in_log",
                "no_new_quest",
                "no_new_quests",
                "not_in_log",
            ) or reason in ("not_in_log", "already_in_log"):
                blocked = code if code and code != "failed" else reason
                return f"policy ended with {blocked or 'not_in_log'} and no observed progress"
            offers = _quest_offer_ids(result)
            accepted_ids = {
                int(quest_id)
                for quest_id in (quest_log or {})
                if isinstance(quest_id, int)
                or (isinstance(quest_id, str) and quest_id.isdigit())
            }
            if (
                result.get("kind") in ("gossip", "quest_list", "quest_details")
                and offers
                and all(quest_id in accepted_ids for quest_id in offers)
            ):
                return "dialog only offered quests already in g.quest_log"
    if _recent_death_zone_failure(report) is not None:
        return (
            "movement into a recent death area was blocked; choose a different route, "
            "target or preparation"
        )
    result_code = str(result.get("result") or "").lower() if isinstance(result, dict) else ""
    no_path_failure = result_code == "no_path" or any(
        isinstance(failure, dict)
        and str(failure.get("action") or "") in ("move_to", "move_heading", "explore")
        and (
            str(failure.get("result") or "").lower() == "no_path"
            or str(failure.get("reason") or "").lower()
            in ("no_path", "no route", "end is off the mesh")
            or "no reachable walkable point" in str(failure.get("reason") or "").lower()
        )
        for failure in (report.get("failed_actions") or [])
    )
    if no_path_failure:
        return (
            "movement had no reachable path; choose a different heading or observed safe "
            "waypoint"
        )
    failed_actions = [
        failure
        for failure in (report.get("failed_actions") or [])
        if isinstance(failure, dict)
    ]
    if any(
        failure.get("action") == "sell_item"
        and failure.get("reason") in ("vendor_not_visible", "vendor_out_of_range")
        for failure in failed_actions
    ):
        return (
            "no vendor was reachable to buy the item; free a slot with g.destroy_item or "
            "move to a visible vendor and retry"
        )
    if any(
        failure.get("action") in ("repair_item", "repair_items")
        and failure.get("reason")
        in ("repairer_not_visible", "repairer_out_of_range", "no_repair_update")
        for failure in failed_actions
    ):
        return (
            "no repair was observed; repair does not need a free bag slot, and destroying an "
            "item earns no coin. If g.me['money'] is low, sell a low-value non-quest item "
            "from g.inventory_details['items'] to a visible vendor, then retry the repair"
        )
    if any(
        failure.get("action") == "accept_quest"
        and failure.get("reason") == "already_in_log"
        for failure in failed_actions
    ):
        return (
            "quest is already in g.quest_log; advance its live objective instead of accepting "
            "it again"
        )
    if any(
        failure.get("action") == "destroy_item"
        and failure.get("reason") == "item_not_in_bag"
        for failure in failed_actions
    ):
        return (
            "destroy_item used an invalid item GUID; use an item's `guid` from "
            "g.inventory_details['items'] and retry"
        )
    if progress.get("changed") is False and progress.get("oscillation") is True:
        return (
            "movement returned to a recently visited location without observed progress; "
            "choose a different destination, target or work-plan step"
        )
    reason_code = str(report.get("reason") or "").lower()
    if reason_code == "interrupted" and _policy_interrupted_by_death(report):
        return (
            "policy ended because this character died; change the route, encounter or "
            "work-plan step before retrying"
        )
    if reason_code == "interrupted" and _policy_interrupted_by_unexpected_attack(report):
        return (
            "a non-combat policy was interrupted by an unexpected attack; inspect attackers "
            "and health, then fight or retreat before resuming"
        )
    if reason_code in ("timeout", "error") and progress.get("changed") is False:
        return f"policy {reason_code} without observed progress"
    return None


def _policy_interrupted_by_death(report: dict | None) -> bool:
    if not isinstance(report, dict) or report.get("reason") != "interrupted":
        return False
    detail = str(report.get("detail") or "").strip().casefold()
    return detail == "this character died" or "character died" in detail


def _policy_interrupted_by_unexpected_attack(report: dict | None) -> bool:
    if not isinstance(report, dict) or report.get("reason") != "interrupted":
        return False
    detail = str(report.get("detail") or "").casefold()
    return "unexpected attack" in detail


def _result_object(value: object) -> dict | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _recent_death_zone_failure(report: dict | None) -> dict | None:
    """Return the first movement or exploration failure caused by a death area."""
    if not isinstance(report, dict):
        return None
    for failure in report.get("failed_actions") or []:
        if not isinstance(failure, dict):
            continue
        if (
            str(failure.get("action") or "") in ("move_to", "move_heading", "explore")
            and str(failure.get("reason") or "") == "recent_death_zone"
        ):
            return failure
    result = _result_object(report.get("result"))
    if result is not None and str(result.get("reason") or "") == "recent_death_zone":
        return result
    return None


def _failure_heading(failure: dict | None) -> str | None:
    if not isinstance(failure, dict):
        return None
    for key in ("requested_heading", "heading"):
        value = failure.get(key)
        if isinstance(value, str) and value in _COMPASS_HEADINGS:
            return value
    args = failure.get("args")
    if isinstance(args, (list, tuple)):
        for value in args[:2]:
            if isinstance(value, str) and value in _COMPASS_HEADINGS:
                return value
    return None


def _blocked_explore_headings_from_report(report: dict | None) -> list[str]:
    """Read headings that one policy report observed as unsafe or unreachable."""
    headings: list[str] = []
    if not isinstance(report, dict):
        return headings
    candidates = [
        failure
        for failure in (report.get("failed_actions") or [])
        if isinstance(failure, dict)
    ]
    result = _result_object(report.get("result"))
    if result is not None:
        candidates.append(result)
    for candidate in candidates:
        reason = str(candidate.get("reason") or "").casefold()
        result_code = str(candidate.get("result") or "").casefold()
        blocked = (
            reason == "recent_death_zone"
            or result_code == "no_path"
            or reason in ("no_path", "end is off the mesh")
            or "no reachable walkable point" in reason
        )
        if not blocked:
            continue
        action = str(candidate.get("action") or "")
        if action and action not in ("move_to", "move_heading", "explore"):
            continue
        heading = _failure_heading(candidate)
        if heading and heading not in headings:
            headings.append(heading)
    return headings


def _recent_blocked_explore_headings(
    last_report: dict | None,
    recent_episodes: list[dict] | None = None,
    *,
    limit: int = DEATH_LOOP_HISTORY_EPISODES,
) -> list[str]:
    """Keep unsafe or unreachable headings visible across adjacent short turns."""
    headings = _blocked_explore_headings_from_report(last_report)
    episodes = [
        episode for episode in (recent_episodes or []) if isinstance(episode, dict)
    ]
    for episode in reversed(episodes[-max(1, int(limit)) :]):
        report = episode.get("report")
        if not isinstance(report, dict):
            continue
        for heading in _blocked_explore_headings_from_report(report):
            if heading not in headings:
                headings.append(heading)
    return headings


def _safe_explore_headings(
    blocked_headings: list[str], recent_explore_headings: object
) -> list[str]:
    """Return unblocked compass headings, preferring the least recently tried."""
    blocked = {
        str(heading).lower()
        for heading in blocked_headings
        if isinstance(heading, str)
    }
    counts: dict[str, int] = {}
    for item in recent_explore_headings or []:
        if not isinstance(item, dict):
            continue
        heading = str(item.get("heading") or "").lower()
        if heading in _COMPASS_HEADINGS:
            with contextlib.suppress(TypeError, ValueError):
                counts[heading] = int(item.get("count") or 0)
    available = [heading for heading in _COMPASS_HEADINGS if heading not in blocked]
    return sorted(
        available,
        key=lambda heading: (
            counts.get(heading, 0),
            _COMPASS_HEADINGS.index(heading),
        ),
    )


def _blocked_explore_heading_policy_conflict(
    source: str,
    blocked_headings: list[str],
    *,
    params: dict | None = None,
) -> dict | None:
    """Reject a non-combat policy that hardcodes an observed blocked heading."""
    blocked = {
        str(heading).lower()
        for heading in (blocked_headings or [])
        if isinstance(heading, str) and heading in _COMPASS_HEADINGS
    }
    if not blocked or not isinstance(source, str) or not source.strip():
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    assignments: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault(target.id, []).append(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            assignments.setdefault(node.target.id, []).append(node.value)

    def constant_headings(node: ast.AST | None) -> set[str]:
        if node is None:
            return set()
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.lower()
            return {value} if value in _COMPASS_HEADINGS else set()
        if isinstance(node, ast.BoolOp):
            found: set[str] = set()
            for value in node.values:
                found.update(constant_headings(value))
            return found
        if isinstance(node, ast.IfExp):
            return constant_headings(node.body) | constant_headings(node.orelse)
        return set()

    parameter_headings = {
        str(key): str(value).lower()
        for key, value in (params or {}).items()
        if isinstance(value, str)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        function = node.func
        if not (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "g"
            and function.attr == "explore"
        ):
            continue
        argument = node.args[0]
        possible: set[str] = set()
        if isinstance(argument, ast.Name):
            if argument.id in parameter_headings:
                possible.add(parameter_headings[argument.id])
            else:
                values = assignments.get(argument.id) or []
                if len(values) == 1:
                    possible.update(constant_headings(values[0]))
        else:
            possible.update(constant_headings(argument))
        conflict = sorted(possible & blocked)
        if conflict:
            return {"action": "explore", "headings": conflict}
    return None


def _talk_to_name_policy_conflict(
    source: str, *, params: dict | None = None
) -> dict | None:
    """Reject a literal NPC name passed where g.talk_to requires an observed GUID."""
    if not isinstance(source, str) or not source.strip():
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    assignments: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            assignments[node.targets[0].id] = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            assignments[node.target.id] = node.value

    def string_value(node: ast.AST | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            if isinstance((params or {}).get(node.id), str):
                return str(params[node.id])
            assigned = assignments.get(node.id)
            if isinstance(assigned, ast.Constant) and isinstance(assigned.value, str):
                return assigned.value
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if not (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "g"
            and function.attr == "talk_to"
        ):
            continue
        argument = node.args[0] if node.args else None
        if argument is None:
            for keyword in node.keywords:
                if keyword.arg in ("guid", "npc"):
                    argument = keyword.value
                    break
        name = string_value(argument)
        if name:
            return {"action": "talk_to", "name": name}
    return None


def _replan_requires_new_route(reason: str | None) -> bool:
    text = str(reason or "").casefold()
    return any(
        marker in text
        for marker in (
            "character died",
            "recent death",
            "death area",
            "death loop",
            "recent_death_zone",
        )
    )


def _replan_claims_hostility(reason: str | None) -> bool:
    text = str(reason or "").casefold()
    return any(
        marker in text
        for marker in (
            "hostile creature",
            "hostile mob",
            "nearby hostile",
            "enemy nearby",
            "enemies nearby",
        )
    )


def _mentions_hostility(value: object) -> bool:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    ).casefold()
    return any(marker in text for marker in ("hostile", "enemy", "enemies"))


def _replan_instruction(reason: str | None) -> str:
    if _replan_requires_new_route(reason):
        return (
            "Do not revise or resend the policy or destination that just died or was blocked "
            "by a recent death area. Update the work_plan current step or switch to its "
            "fallback, then write a fresh run_policy for a different target, route, or "
            "preparation."
        )
    return (
        "Preserve the goal and unchanged plan. Update the current step or switch to the "
        "fallback, then run one concrete policy/skill for the revised step."
    )


def _quest_offer_ids(value: object) -> list[int]:
    """Read offered quest ids from a dialog or policy result without guessing."""
    if not isinstance(value, dict):
        return []
    ids = []
    quest_id = value.get("quest_id")
    if isinstance(quest_id, int):
        ids.append(quest_id)
    offers = value.get("quests") or value.get("quest_items") or []
    if isinstance(offers, list):
        for offer in offers:
            offer_id = offer.get("quest_id") if isinstance(offer, dict) else offer
            if isinstance(offer_id, int):
                ids.append(offer_id)
    return list(dict.fromkeys(ids))


def _active_quest_briefing(
    active_quest_ids: set[int] | None,
    active_quests: list[dict] | None,
) -> str:
    """Describe accepted quest work from client-observed objectives only."""
    entries = []
    for quest in list(active_quests or [])[:3]:
        if not isinstance(quest, dict) or quest.get("complete"):
            continue
        quest_id = quest.get("quest_id")
        title = _clip_text(quest.get("title", ""), 80)
        objective = _clip_text(
            quest.get("objective_text")
            or next(iter(quest.get("objective_lines") or []), "")
            or "read the objective in g.quest_log",
            120,
        )
        direction = _clip_text(quest.get("directions") or "", 180)
        counts = quest.get("counts") or []
        progress = f" observed counts {counts}" if counts else ""
        label = f"{quest_id} {title}".strip()
        detail = f"{label}: {objective}{progress}"
        if direction:
            detail += f"; directions: {direction}"
        if quest.get("item_targets") and not quest.get("kill_targets"):
            detail += "; source creature not yet identified from client observations"
        entries.append(detail)
    if entries:
        return " Active quests already in g.quest_log: " + "; ".join(entries) + "."
    ids = sorted(int(quest_id) for quest_id in (active_quest_ids or set()))
    if ids:
        return f" Active quest ids already in g.quest_log: {ids}."
    return ""


def _failed_target_name(failure: dict) -> str:
    """Recover an observed target name from a failed action's original arguments."""
    values = list(failure.get("args") or [])
    kwargs = failure.get("kwargs")
    if isinstance(kwargs, dict):
        values.extend(kwargs.values())
    for value in values:
        if isinstance(value, dict) and isinstance(value.get("name"), str) and value["name"].strip():
            return _clip_text(value["name"].strip(), 80)
    return ""


def diagnose_policy_report(
    report: dict | None,
    *,
    active_quest_ids: set[int] | None = None,
    active_quests: list[dict] | None = None,
) -> list[str]:
    """Turn observed action failures into concise feedback without choosing a policy."""
    if not isinstance(report, dict):
        return []
    active_ids = {int(quest_id) for quest_id in (active_quest_ids or set())}
    active_ids.update(
        int(quest["quest_id"])
        for quest in (active_quests or [])
        if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
    )
    active_brief = _active_quest_briefing(active_ids, active_quests)
    notes = []
    runtime_error = str(report.get("error") or "").strip()
    if report.get("reason") == "error" and runtime_error:
        last_line = runtime_error.splitlines()[-1]
        if "'dict' object has no attribute" in last_line and any(
            key in last_line
            for key in (
                "suggested_target_waypoint",
                "preferred_heading",
                "suggested_search_waypoint",
                "required_next",
                "active_quests",
            )
        ):
            notes.append(
                f"The policy raised {last_line}. g.decision_brief is a dict, not an object: "
                "read keys with brackets or .get(), for example "
                "g.decision_brief.get('suggested_target_waypoint') or "
                "g.decision_brief['preferred_heading']."
            )
        elif ("NameError" in last_line or "AttributeError" in last_line) and "context" in last_line:
            notes.append(
                "The policy raised "
                f"{last_line}. Policy code receives only g; use g.decision_brief for this "
                "decision's host guidance, or read live state from g.quest_targets, "
                "g.work_plan, g.sightings and g.nearby(). There is no context variable."
            )
        elif missing := re.search(
            r"NameError: name '([A-Za-z_][A-Za-z0-9_]*)' is not defined", last_line
        ):
            name = missing.group(1)
            if name in ALLOWED_POLICY_MODULES:
                notes.append(
                    f"The policy raised {last_line}. {name} is an allowed module but is not "
                    f"a built-in global: add `import {name}` inside the policy before using "
                    f"{name}.*"
                )
            else:
                notes.append(
                    f"The policy raised {last_line}. That name is not defined in the policy "
                    "scope; define it or read it from live g observations before use."
                )
        elif (
            "syntax error" in last_line.lower()
            and "unterminated string literal" in last_line.lower()
        ):
            notes.append(
                f"The policy raised {last_line}. A text value containing an apostrophe must use "
                "double quotes or an escaped apostrophe, for example \"O'Brien\". Fix the "
                "quoted literal and resend the whole policy."
            )
        elif "list indices must be integers or slices, not str" in last_line:
            notes.append(
                f"The policy raised {last_line}. g.nearby(...) returns a list of observation "
                "dicts; use g.nearest(...) when you want one dict or None, or check the list "
                "with `matches = g.nearby(...)` and assign `target = matches[0]` before "
                "reading target['position'] or passing target to face/attack/observe/loot."
            )
        elif "unhashable type: 'list'" in last_line:
            notes.append(
                f"The policy raised {last_line}. A list was passed where a unit dict was "
                "expected. Assign `target = matches[0]` from g.nearby(...), or use "
                "g.nearest(...), before g.face, g.attack, g.observe or g.loot."
            )
        elif "KeyError: 0" in last_line:
            notes.append(
                f"The policy raised {last_line}. It likely indexed a dict with [0] instead of "
                "a list; check that a g.sightings(...) result is a list before indexing it, "
                "and never query an inventory item name or item_id as a creature."
            )
        elif "KeyError: 'required_item_id'" in last_line:
            notes.append(
                f"The policy raised {last_line}. Quest objectives are nested under each quest's "
                "`objectives` list; do not read quest['required_item_id'] at the top level. "
                "Use g.inventory_details['items'][...]['required_by_active_quest'] to avoid "
                "active quest items when freeing bag space."
            )
        elif "required_by_active_quest" in last_line:
            notes.append(
                f"The policy raised {last_line}. g.inventory entries contain guid, entry, type, "
                "count, durability, max_durability and broken only. Read "
                "g.inventory_details['items'] for item names, category, quality and "
                "required_by_active_quest, then pass that entry's `guid` or one of its "
                "`guids` to destroy_item, sell_item or repair_item."
            )
        elif "available_quests" in last_line or "fresh_offer_ids" in last_line:
            notes.append(
                f"The policy raised {last_line}. g.dialog has no 'available_quests' or "
                "'fresh_offer_ids' key. Observed dialog offers are in g.dialog['quests'] "
                "(or g.dialog['quest_items']); after talk_to, read opened.get('quests') and call "
                "g.accept_quest(npc, quest_id) for an id not in g.quest_log. In decision context, "
                "fresh_offer_ids belongs to g.decision_brief['open_quest_dialog']."
            )
        elif "object NoneType can't be used in 'await' expression" in last_line:
            notes.append(
                f"The policy raised {last_line}. A synchronous observation was awaited. Do not "
                "await g.nearby, g.nearest, g.sightings, g.journal, g.me, g.quest_log, "
                "g.quests, g.inventory, g.inventory_details, g.spatial or g.decision_brief. "
                "Use await only with async actions such as g.move_to, g.explore, g.attack, "
                "g.cast, g.talk_to, g.accept_quest, g.complete_quest or g.choose_reward."
            )
        else:
            notes.append(
                f"The policy raised {last_line}. Fix that runtime error before retrying; "
                "do not resend the same source unchanged."
            )
    if _policy_interrupted_by_unexpected_attack(report):
        notes.append(
            "The previous non-combat policy was interrupted by an unexpected attack. Check "
            "g.me['attackers'] and health in the next policy, then fight or move out of danger "
            "before resuming travel or searching. A policy that expects combat should include "
            "its own fight or retreat branch."
        )
    result = report.get("result")
    if isinstance(result, dict) and (
        result.get("kind") == "offer_reward"
        or result.get("dialog_kind") == "offer_reward"
    ):
        notes.append(
            "The policy stopped at a reward offer. The response has result='opened' and "
            "kind='offer_reward'. Call choose_reward with the open dialog's guid, offered "
            "quest id and choice index instead of calling talk_to again."
        )
    result_text = json.dumps(result, ensure_ascii=False, default=str).lower()
    progress = report.get("progress")
    changed = bool(progress.get("changed")) if isinstance(progress, dict) else False
    if isinstance(result, dict):
        code = str(result.get("result") or "").lower()
        reason = str(result.get("reason") or "").lower()
        if code == "partial" and isinstance(result.get("remaining_yards"), (int, float)):
            remaining = float(result["remaining_yards"])
            if remaining > 0:
                notes.append(
                    f"The policy returned partial movement with {remaining:g} path yards "
                    "remaining. Partial is progress, not failure: continue g.move_to from the "
                    "new position in a short loop until arrived (or until a visible target "
                    "interrupts), then engage or interact in the same policy."
                )
        if (
            code.endswith("still_alive")
            or code == "target_alive"
            or reason in ("target_not_killed", "not_killed", "still_alive")
        ):
            notes.append(
                "The policy returned while its target was still alive. g.attack only starts "
                "autoattack; use a suitable offensive spell from g.me['spellbook'] when one is "
                "available, continue observing/acting until the target dies or combat ends, and "
                "do one final g.observe before declaring failure."
            )
        target_value = result.get("target")
        target_seems_alive = (
            isinstance(target_value, str) and bool(target_value.strip())
        ) or (
            isinstance(target_value, dict)
            and target_value.get("alive") is True
            and int(target_value.get("health") or 1) > 0
        )
        if (
            code in ("target_found", "target_observed")
            and target_seems_alive
        ):
            notes.append(
                "The policy stopped after finding a live target without attacking it. Moving "
                "to or observing a target does not damage it; move into melee range, face it, "
                "call g.attack and cast an offensive spell if available, then stay in the "
                "observation loop until it dies or you must disengage. The next model turn "
                "can be a minute away, so a nearby live target will attack this character "
                "while it waits."
            )
        if code == "no_lootable_corpse_observed" or reason == "no_lootable_corpse_observed":
            note = (
                "No lootable corpse was observed after combat. Refresh the target: if it is "
                "alive, continue combat; if it is dead and lootable=false for two or three "
                "consecutive checks, the corpse has no loot available and the policy should "
                "move on instead of looping to timeout. If it is dead and lootable=true, call "
                "g.loot promptly."
            )
            if any(
                isinstance(failure, dict) and failure.get("action") == "cast"
                for failure in (report.get("failed_actions") or [])
            ):
                note += (
                    " Check the failed cast: move into melee range and obtain line of sight, "
                    "and for an enemy use a spell whose description deals damage (not a heal "
                    "for a friendly target). A failed or timed-out cast must not end the fight "
                    "loop: set that spell aside, keep autoattacking and observing the target "
                    "until it is dead, then confirm lootable before returning."
                )
            notes.append(note)
        if code == "killed_no_loot" and any(
            target.get("kind") == "item" and target.get("complete") is False
            for quest in (active_quests or [])
            if isinstance(quest, dict)
            for target in (quest.get("objective_progress") or [])
            if isinstance(target, dict)
        ):
            notes.append(
                "The killed creature produced none of the required quest item. Read the quest "
                "details for the creature types named there, compare them with "
                "situation.recent_creature_sightings and g.sightings, and do not keep farming "
                "an unrelated creature."
            )
        if code in ("quest_not_found", "no_quest_found"):
            notes.append(
                "The dialog opened but no offered quest matched the policy's check. Inspect the "
                "returned dialog kind and offers for every branch; do not require "
                "kind='quest_details'. For quest_list use reply['quests'] and pass an observed "
                "offered quest_id to accept_quest."
            )
        dialog_kind = str(
            result.get("dialog_kind") or result.get("kind") or ""
        ).lower()
        if not changed and dialog_kind in ("quest_details", "quest_list", "gossip"):
            offered = _quest_offer_ids(result)
            fresh = [quest_id for quest_id in offered if quest_id not in active_ids]
            active_offers = [quest_id for quest_id in offered if quest_id in active_ids]
            if dialog_kind in ("quest_list", "quest_details") and active_offers:
                note = (
                    f"The dialog offered active quest(s) {active_offers}, already in "
                    "g.quest_log. If this NPC is their current speak_with objective or "
                    "turn-in target, call g.complete_quest(npc, quest_id) next and handle "
                    "request_items/offer_reward; do not call talk_to again."
                )
                if fresh:
                    note += (
                        f" Fresh offer(s) {fresh} can be accepted after handling the active "
                        "quest."
                    )
                notes.append(note)
            elif offered and not fresh:
                notes.append(
                    "The dialog only offered quests already in g.quest_log "
                    f"({offered}).{active_brief} Observing or talking again cannot accept them; "
                    "advance or "
                    "turn in an active quest objective first, and move elsewhere only if no "
                    "active objective remains workable."
                )
            elif fresh:
                notes.append(
                    "The policy stopped after opening a quest dialog with fresh offers "
                    f"({fresh}). Observing a dialog does not accept it; call accept_quest with "
                    "an offered id not in g.quest_log in the same policy."
                )
            elif active_ids:
                notes.append(
                    f"The dialog offered no new quest.{active_brief} Do not retry talk_to or "
                    "accept_quest there; advance or turn in an active objective instead."
                )
            else:
                notes.append(
                    "The policy observed a quest dialog without taking the next action. "
                    "Observing a dialog does not accept an offered quest; if a quest_id or "
                    "quests offer is present, "
                    "call accept_quest in the same policy when accepting is intended."
                )
        if not changed and code in ("no_new_quest", "no_new_quests"):
            offered = _quest_offer_ids(result)
            fresh = [quest_id for quest_id in offered if quest_id not in active_ids]
            if offered and not fresh:
                notes.append(
                    "The dialog only offered quests already in g.quest_log "
                    f"({offered}).{active_brief} Do not retry accept_quest for them; advance or "
                    "turn in an "
                    "active objective first, and move elsewhere only if no active objective "
                    "remains workable."
                )
            elif active_ids:
                notes.append(
                    f"The character already has active quests in g.quest_log.{active_brief} "
                    "Do not retry acceptance; advance or turn in an "
                    "active objective first, and check why it is unworkable before moving on."
                )
            elif offered:
                notes.append(
                    "The dialog returned an offered quest_id but the policy did not accept it. "
                    "Check both reply['quest_id'] and reply['quests'], and call accept_quest "
                    "with an offered id not in g.quest_log."
                )
            else:
                notes.append(
                    "The dialog produced no new offer for this policy. Check current_quest_offers "
                    "and visible yellow_exclamation givers; if talk_to returned quest_details, "
                    "read reply['quest_id'] or reply['quests'] rather than a quest_details list."
                )
    result_code = str(result.get("result") or "").lower() if isinstance(result, dict) else ""
    if report.get("reason") == "finished" and result is None and not changed:
        notes.append(
            "The policy finished without returning a result or changing game state. Ensure "
            "every branch returns a concrete result, and make the no-visible-target branch "
            "call g.explore along the supported heading or move to an observed waypoint."
        )
    execution = report.get("execution") if isinstance(report.get("execution"), dict) else {}
    if (
        report.get("reason") == "finished"
        and not report.get("failed_actions")
        and (execution.get("saved_skill") or execution.get("skill"))
        and isinstance(result, dict)
        and str(result.get("result") or "").lower()
        in ("arrived", "searched_waypoint", "partial")
        and any(
            target.get("kind") == "item" and target.get("complete") is False
            for quest in (active_quests or [])
            if isinstance(quest, dict)
            for target in (quest.get("objective_progress") or [])
            if isinstance(target, dict)
        )
    ):
        notes.append(
            "The previous policy only moved or searched and did not collect the required "
            "quest item, so its saved collection skill is not proven. Read the quest "
            "details to identify the creature type that supplies the item and hunt that "
            "creature; do not reuse the saved skill unchanged."
        )
    target_unseen = any(
        marker in result_text
        for marker in (
            "not_observed",
            "not found",
            "no_target",
            "not visible",
            "no_search_destination",
        )
    ) or (
        result_code.startswith("no_")
        and result_code.endswith("observed")
        and result_code != "no_lootable_corpse_observed"
    )
    if not changed and target_unseen:
        notes.append(
            "The previous policy returned because its target was not currently visible, "
            "without changing position or game state. A visibility check cannot discover an "
            "out-of-view target by itself; this policy must move (prefer g.explore along a "
            "map- or quest-supported heading for unknown terrain) or use other observed state."
        )
    for failure in list(report.get("failed_actions") or [])[-3:]:
        if not isinstance(failure, dict):
            continue
        action = str(failure.get("action") or "")
        reason = str(failure.get("reason") or "")
        if action in ("move_to", "move_heading", "explore") and reason == "recent_death_zone":
            recent_death = failure.get("recent_death_position")
            position_text = f" at {recent_death}" if recent_death else ""
            distance = failure.get("destination_distance_yards")
            distance_text = (
                f" ({float(distance):g} yards from that death)"
                if isinstance(distance, (int, float))
                else ""
            )
            heading = _failure_heading(failure)
            heading_text = f" along {heading!r}" if heading else ""
            if action == "move_to":
                notes.append(
                    f"Movement was blocked because the destination is inside a recent death "
                    f"area{position_text}{distance_text}. This area has repeatedly killed this "
                    "character. Do not resend the same destination or route; choose a different "
                    "target, route or preparation and update the work_plan."
                )
            else:
                notes.append(
                    f"g.{action} was blocked{heading_text} because its route entered a recent "
                    f"death area{position_text}{distance_text}. This area has repeatedly killed "
                    "this character. Do not repeat that heading or route from here; choose a "
                    "different heading, target, or preparation and update the work_plan."
                )
        elif action == "move_to" and reason == "invalid_destination":
            notes.append(
                "g.move_to accepts either three numeric coordinates or one observed target/"
                "position dict with x, y and z. Assign `target = g.nearest(...)`, verify it is "
                "not None, then call `await g.move_to(target)` or pass its position coordinates."
            )
        elif action == "accept_quest" and reason == "already_in_log":
            notes.append(
                "That quest is already active in g.quest_log. Accepting it again cannot advance "
                "the quest; do not call g.accept_quest for that id. Read the quest's live "
                "objective_text and objective_progress and pursue or turn in the remaining step."
            )
        elif reason == "inventory_full":
            notes.append(
                "The action failed because every bag slot is full. Read "
                "g.inventory_details['bags'] and g.inventory_details['items'] (use an item's "
                "`guid` and required_by_active_quest flag). A partial stack reduction does not "
                "free a slot; omit count to empty one stack (use each GUID in item['guids'] "
                "when an entry has multiple stacks, because item['count'] aggregates them). "
                "Free enough slots for every granted reward item by selling whole stacks to a "
                "visible vendor with g.sell_item(item_guid), or by calling "
                "g.destroy_item(item_guid) when no vendor is visible. Then retry the reward."
            )
        elif action == "sell_item" and reason:
            if reason in ("vendor_not_visible", "vendor_out_of_range", "cant_find_vendor"):
                notes.append(
                    "No vendor was within reach. Do not guess a vendor name. If a bag slot must "
                    "be freed now, call g.destroy_item(item_guid) on a low-value "
                    "non-quest item from g.inventory_details['items']; otherwise use "
                    "g.visible_vendors, g.nearby(is_vendor=True) or "
                    "g.sightings(is_vendor=True), move within 5 yards of a verified vendor, "
                    "then retry g.sell_item(item, vendor)."
                )
            elif reason == "item_not_in_bag":
                notes.append(
                    "Only items in the backpack or equipped bags can be sold. Equipment "
                    "cannot be sold directly; use g.inventory_details to choose a bag item."
                )
            elif reason == "invalid_count":
                notes.append(
                    "Sell count must be between 1 and the chosen stack's observed count. "
                    "inventory_details['items'][i]['count'] aggregates multiple stacks; omit "
                    "count to sell the entire selected GUID or use g.inventory to read that "
                    "stack's count."
                )
            elif reason == "no_inventory_update":
                notes.append(
                    "The sale was sent but no inventory removal, money increase or server result "
                    "was observed. Re-read g.inventory and g.me['money'] before deciding whether "
                    "the item is still present instead of resending the same sale blindly."
                )
            else:
                notes.append(
                    f"The vendor rejected that sale ({reason}). Choose a different low-value "
                    "non-quest bag item or a different vendor; quest and equipped items may "
                    "not be sellable."
                )
        elif action == "destroy_item" and reason:
            if reason == "item_not_in_bag":
                notes.append(
                    "No bag item with that GUID was observed. Use g.inventory or "
                    "g.inventory_details['items'][i]['guids'] to get an item GUID; never pass "
                    "the numeric item entry as the item argument."
                )
            elif reason == "invalid_count":
                notes.append(
                    "Destroy count must be between 1 and the observed stack count. Read the "
                    "item's observed count from g.inventory before retrying."
                )
            else:
                notes.append(
                    f"destroy_item failed ({reason}). Check the observed item GUID and count "
                    "in g.inventory, then choose a non-quest bag item."
                )
        elif action in ("repair_item", "repair_items") and reason:
            if reason in ("repairer_not_visible", "repairer_out_of_range", "no_position"):
                notes.append(
                    "No repair-capable NPC was within reach. Do not guess a repairer name. "
                    "Use g.visible_repairers, g.nearby(can_repair=True) or "
                    "g.sightings(can_repair=True), move within 5 yards of the confirmed "
                    "repairer, then retry g.repair_item(item_guid, vendor) or "
                    "g.repair_items(vendor)."
                )
            elif reason == "item_not_owned":
                notes.append(
                    "The item GUID was not observed in this character's equipment or bags. "
                    "Read g.inventory_details['equipment'] or ['items'] and pass that item's "
                    "`guid` to g.repair_item; use g.repair_items to repair all damaged items."
                )
            elif reason == "not_repairable":
                notes.append(
                    "That item has max_durability 0 in g.inventory_details, so it does not "
                    "need repair. Choose a damaged item with max_durability > durability or "
                    "call g.repair_items."
                )
            elif reason == "no_repair_update":
                notes.append(
                    "The repair request produced no observed durability increase or coin "
                    "spend, which usually means g.me['money'] cannot cover the repair fee. "
                    "Repair does not require a free bag slot, and destroying an item earns no "
                    "coin. Choose a low-value non-quest entry from g.inventory_details['items'] "
                    "(not g.inventory), pass its guid to g.sell_item(item_guid, vendor_guid) at "
                    "a visible vendor such as the repairer, then retry repair in the same turn. "
                    "Otherwise confirm the repairer is still visible and within 5 yards."
                )
            else:
                notes.append(
                    f"The repair action failed ({reason}). Re-read g.me['money'] and "
                    "g.inventory_details, confirm a visible repairer with "
                    "g.nearby(can_repair=True), and retry on a damaged item."
                )
        elif action == "talk_to" and reason == "invalid_arguments":
            notes.append(
                "g.talk_to takes the observed NPC object or GUID as its `guid` argument: call "
                "`await g.talk_to(npc)` or `await g.talk_to(guid)`, not `talk_to(npc=...)`. "
                "Then use g.accept_quest(npc, quest_id) or g.complete_quest(npc, quest_id)."
            )
        elif action == "talk_to" and reason == "error":
            notes.append(
                "g.talk_to rejected its target, often because a name string was passed instead "
                "of an observed NPC or GUID. Resolve the observed object first with "
                "`npc = g.nearest(name=...)`, verify it is not None, move within range, then call "
                "`await g.talk_to(npc)`."
            )
        elif action == "loot" and reason in ("didnt_kill", "target_alive"):
            notes.append(
                "The target was not dead when loot was requested. Use g.observe(target) to "
                "refresh the same target and check lootable before opening its loot."
            )
        elif action == "attack" and reason in ("server_rejected", "target_dead"):
            target_name = _failed_target_name(failure)
            subject = f" on {target_name}" if target_name else ""
            notes.append(
                f"After an attack rejection{subject}, the target may be friendly, dead or "
                "not attackable; do "
                "not retry the same GUID. Refresh it with g.observe(target) and choose a live "
                "creature whose observed name or entry matches the active objective, an observed "
                "attacker, or a different active objective. npc_flags=0 only excludes "
                "quest/service NPCs and does not prove hostility. After moving, refresh and face "
                "the target before attacking."
            )
        elif action == "attack" and reason == "invalid_arguments":
            notes.append(
                "g.attack requires the observed target as its argument. Assign "
                "`target = g.nearest(...)`, verify it is not None, then call "
                "`await g.attack(target)` or `await g.attack(target['guid'])`. Do not call "
                "g.attack() without a target."
            )
        elif action == "cast" and reason:
            if reason == "line_of_sight":
                notes.append(
                    "The cast was rejected (line_of_sight). Move closer to the target using "
                    "g.move_to until arrived, then face it again; confirm the target is visible "
                    "and alive. Autoattack requires melee range, and an enemy attack spell "
                    "needs a damaging description, not a heal for a friendly target."
                )
            elif reason == "timeout":
                notes.append(
                    "The cast timed out. A timeout is not a reason to keep repeating that "
                    "spell id or to break out of combat while the target is alive. Select a "
                    "different learned spell by matching g.me['spellbook'] name/description "
                    "and passive=false, set the timed-out id aside for this fight, and keep "
                    "autoattacking/observing until the target is dead or lootable."
                )
            elif reason == "bad_targets":
                notes.append(
                    "The cast was rejected because the target did not match the spell's "
                    "requirements. Check the observed spell description: healing spells require "
                    "yourself or a friendly target, while damaging spells require a live enemy. "
                    "Assign a live target from g.nearest(...) after checking it is not None, and "
                    "call g.cast(spell_id, target); pass g.me or None only for a self-targeted "
                    "spell. Do not repeat the same invalid cast."
                )
            elif reason in ("not_in_spellbook", "not_known"):
                notes.append(
                    f"The cast was rejected ({reason}): that spell is not in this client's "
                    "observed spellbook. Choose an entry from g.me['spellbook'] and pass its "
                    "integer `id` or exact observed `name`; do not invent spell ids."
                )
            elif reason == "ambiguous_spell_name":
                notes.append(
                    "The cast name matched more than one observed spellbook entry. Pass the "
                    "specific observed spell `id` from g.me['spellbook'] instead of a name."
                )
            elif reason.startswith("equipped_item_class"):
                notes.append(
                    f"The cast was rejected ({reason}): the currently equipped item is not "
                    "accepted by that spell, or the required item is broken (durability 0). "
                    "Inspect g.inventory_details['equipment'] durability/max_durability and "
                    "broken; repair broken gear at a repairer with g.repair_item(guid, "
                    "vendor=vendor) or g.repair_items(vendor=vendor). Then inspect "
                    "g.me['spellbook'], test a different observed ability, or rely on "
                    "autoattack until compatible equipment is available."
                )
            elif reason == "no_power":
                notes.append(
                    "The cast failed because the character lacks the spell's power resource. "
                    "Compare the spell's power_type and power_cost in g.me['spellbook'] with "
                    "g.me['mana'], g.me['rage'] and g.me['energy']; do not repeat the cast "
                    "until the matching resource is at least power_cost. Keep autoattacking "
                    "or use an affordable ability while the resource recovers or builds."
                )
            else:
                notes.append(
                    f"The cast was rejected ({reason}). Inspect g.me['spellbook'] descriptions "
                    "and passive=false, available mana and current target state; choose a "
                    "different learned spell whose observed description matches the desired "
                    "effect, or rely on autoattack instead of repeating the unusable spell."
                )
        elif (
            action in ("complete_quest", "request_reward", "choose_reward")
            and reason == "timeout"
        ):
            attempted_npc = _failed_target_name(failure)
            expected_npcs = sorted(
                {
                    str(name)
                    for quest in (active_quests or [])
                    if isinstance(quest, dict) and quest.get("complete") is True
                    for name in (quest.get("speak_with") or [])
                    if str(name).strip()
                }
            )
            if attempted_npc and expected_npcs and attempted_npc not in expected_npcs:
                notes.append(
                    f"The {action} attempt to {attempted_npc} was not acknowledged. The live "
                    f"quest text says to return to {', '.join(expected_npcs[:3])}; move to "
                    "that named turn-in NPC before retrying. A nearby quest giver cannot "
                    "authorize another quest's reward."
                )
            elif attempted_npc:
                notes.append(
                    f"The {action} attempt to {attempted_npc} timed out without an observed "
                    "reward. Confirm the NPC is the one named by the active quest text, then "
                    "re-open the dialog and try selecting a different offered reward choice."
                )
            else:
                notes.append(
                    f"The {action} request timed out. Confirm the turn-in NPC matches the active "
                    "quest text and try again only after observing a fresh reward offer."
                )
        elif reason in ("no_path", "no route", "end is off the mesh") or (
            "no reachable walkable point" in reason
        ):
            notes.append(
                "The client rejected the destination as unreachable. Prefer g.explore along a "
                "supported heading for unknown terrain, or choose a position from a currently "
                "observed object or a remembered client-observed location."
            )
        elif (
            action in ("complete_quest", "request_reward", "choose_reward")
            and reason == "not_in_log"
        ):
            notes.append(
                "That quest is not currently in g.quest_log; it may already be completed or was "
                "never accepted. Check active_quests and g.quest_log, then pursue the next "
                "active quest or available giver instead of repeating this turn-in."
            )
    progress_changes = (
        set(progress.get("changes") or []) if isinstance(progress, dict) else set()
    )
    if report.get("reason") == "timeout" and "combat" in progress_changes:
        notes.append(
            "The policy hit its time limit during combat. A longer low-level fight may need "
            "timeout=120; inside the combat loop, recast an affordable offensive spell while "
            "the target is alive instead of using only one opener and autoattack."
        )
    elif report.get("reason") == "timeout" and not changed:
        notes.append(
            "The policy hit its time limit without observed progress. Check the action results "
            "inside the loop, move into interaction range before attacking or talking, and keep "
            "the wait loop shorter than the policy timeout."
        )
    return notes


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


def _event_progress_changes(events: list[dict]) -> list[str]:
    changes = set()
    for event in events:
        kind = event.get("kind")
        if kind in (
            "quest_accepted",
            "quest_complete",
            "quest_kill",
            "quest_item",
            "quest_rewarded",
        ):
            changes.add("quest_log")
        if kind == "xp_gained" or (
            kind == "quest_rewarded" and int(event.get("experience_reward") or 0) > 0
        ):
            changes.add("xp")
        if kind == "item_changed":
            changes.add("inventory")
    return [name for name in ("quest_log", "xp", "inventory") if name in changes]


def _episode_progress_changed(episode: dict, *, active_objective: bool = False) -> bool | None:
    report = episode.get("report")
    progress = report.get("progress") if isinstance(report, dict) else None
    changed = progress.get("changed") if isinstance(progress, dict) else None
    if not isinstance(changed, bool):
        return None
    if not changed:
        return False
    if active_objective:
        changes = set(progress.get("changes") or [])
        return _advanced_search(report) or bool(
            changes & {"map", "quest_log", "xp", "inventory", "revived"}
        )
    return True


def _episode_died(episode: dict) -> bool:
    report = episode.get("report")
    if not isinstance(report, dict):
        return False
    progress = report.get("progress")
    return _policy_interrupted_by_death(report) or bool(
        isinstance(progress, dict) and progress.get("died") is True
    )


def _recent_death_observations(
    events: list[dict],
    episodes: list[dict],
    *,
    limit: int = 20,
) -> list[dict]:
    """Cluster observed death-cycle events into bounded death observations."""
    ordered = sorted(
        (event for event in events if isinstance(event, dict)),
        key=lambda event: float(event.get("t") or 0.0),
    )
    cycles: list[dict] = []
    active: dict | None = None

    def start_cycle(event: dict, *, released: bool = False) -> dict:
        return {
            "t": float(event.get("t") or 0.0),
            "map": event.get("map"),
            "position": None,
            "saw_release": released,
        }

    for event in ordered:
        kind = event.get("kind")
        if kind == "resurrected":
            if active is not None:
                cycles.append(active)
                active = None
            continue
        if kind in ("character_died_during_inference", "corpse_reclaim_delay"):
            if active is None:
                active = start_cycle(event)
            continue
        if kind == "spirit_released":
            if active is None:
                active = start_cycle(event, released=True)
            elif active.get("saw_release"):
                cycles.append(active)
                active = start_cycle(event, released=True)
            else:
                active["saw_release"] = True
            continue
        if kind == "corpse_query" and event.get("result") == "found":
            if active is None:
                active = start_cycle(event)
            if active.get("position") is None and all(
                isinstance(event.get(axis), (int, float)) for axis in ("x", "y", "z")
            ):
                active["map"] = event.get("map", active.get("map"))
                active["position"] = [
                    round(float(event[axis]), 1) for axis in ("x", "y", "z")
                ]
    if active is not None:
        cycles.append(active)

    observations = []
    for cycle in cycles:
        try:
            observed_at = float(cycle.get("t") or 0.0)
        except (TypeError, ValueError):
            continue
        intent = ""
        turn = None
        for episode in episodes:
            if not isinstance(episode, dict):
                continue
            try:
                created = float(episode.get("created") or 0.0)
            except (TypeError, ValueError):
                continue
            if created <= observed_at:
                intent = str(episode.get("intent") or "")
                turn = episode.get("turn")
        observations.append(
            {
                "t": round(observed_at, 1),
                "turn": turn,
                "map": cycle.get("map"),
                "position": cycle.get("position"),
                "intent": _clip_text(intent, 160),
            }
        )
    return observations[-max(1, limit) :]


def _position_tuple(value: object) -> tuple[float, float, float] | None:
    if isinstance(value, dict):
        raw = [value.get("x"), value.get("y"), value.get("z")]
    elif isinstance(value, (list, tuple)) and len(value) >= 3:
        raw = list(value[:3])
    else:
        return None
    if any(
        isinstance(item, bool) or not isinstance(item, (int, float))
        for item in raw
    ):
        return None
    return (float(raw[0]), float(raw[1]), float(raw[2]))


def _death_area_positions(
    events: list[dict] | None, *, map_id: int | None
) -> list[list[float]]:
    """Extract unique recent death coordinates on the current map."""
    positions: list[list[float]] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        if event.get("map") not in (None, map_id):
            continue
        point = _position_tuple(event.get("position"))
        if point is None:
            continue
        rounded = [round(value, 1) for value in point]
        if rounded not in positions:
            positions.append(rounded)
    return positions


def _death_hazard_clusters(
    events: list[dict] | None,
    *,
    map_id: int | None,
    base_radius_yards: float,
    cluster_distance_yards: float = 150.0,
    max_radius_yards: float = 120.0,
) -> list[dict]:
    """Group nearby recent deaths into bounded danger areas with a safety margin."""
    points: list[tuple[float, float, float]] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        if event.get("map") not in (None, map_id):
            continue
        point = _position_tuple(event.get("position"))
        if point is None:
            continue
        rounded = tuple(round(value, 1) for value in point)
        if rounded not in points:
            points.append(rounded)

    clusters: list[list[tuple[float, float, float]]] = []
    for point in points:
        joined = False
        for cluster in clusters:
            if max(math.dist(point, member) for member in cluster) <= cluster_distance_yards:
                cluster.append(point)
                joined = True
                break
        if not joined:
            clusters.append([point])

    hazards = []
    for cluster in clusters:
        centroid = tuple(
            sum(point[axis] for point in cluster) / len(cluster)
            for axis in range(3)
        )
        spread = max(math.dist(point, centroid) for point in cluster)
        radius = min(
            max_radius_yards,
            max(float(base_radius_yards), spread + float(base_radius_yards)),
        )
        hazards.append(
            {
                "map": map_id,
                "position": [round(value, 1) for value in centroid],
                "radius_yards": round(radius, 1),
                "death_count": len(cluster),
                "death_positions": [
                    [round(value, 1) for value in point] for point in cluster
                ],
            }
        )
    return hazards


def _point_in_death_area(
    position: object,
    avoid_positions: list[object] | None,
    *,
    radius_yards: float,
) -> bool:
    point = _position_tuple(position)
    if point is None or not avoid_positions:
        return False
    for raw in avoid_positions:
        effective_radius = float(radius_yards)
        if isinstance(raw, dict) and "position" in raw:
            death_point = _position_tuple(raw.get("position"))
            with contextlib.suppress(TypeError, ValueError):
                effective_radius = max(
                    effective_radius, float(raw.get("radius_yards") or 0.0)
                )
        else:
            death_point = _position_tuple(raw)
        if death_point is not None and math.dist(point, death_point) <= effective_radius:
            return True
    return False


def _strip_death_area_situation_targets(
    situation: dict,
    avoid_positions: list[object] | None,
    *,
    radius_yards: float,
) -> list[dict]:
    """Remove prior target locations inside recent death areas from model context."""
    if not isinstance(situation, dict) or not avoid_positions:
        return []
    unsafe: list[dict] = []
    seen: set[tuple] = set()

    def remember(quest_id: object, item: dict) -> None:
        key = (
            quest_id,
            item.get("entry"),
            str(item.get("name") or "").casefold(),
        )
        if key in seen:
            return
        seen.add(key)
        record = {
            "quest_id": quest_id,
            "name": item.get("name"),
            "entry": item.get("entry"),
            "reason": "previous_sighting_in_recent_death_area",
        }
        if item.get("prior_quest_id") is not None:
            record["prior_quest_id"] = item.get("prior_quest_id")
        unsafe.append(record)

    for quest in situation.get("active_quests") or []:
        if not isinstance(quest, dict):
            continue
        quest_id = quest.get("quest_id")
        for field in (
            "observed_creature_matches",
            "prior_sightings",
            "related_area_sightings",
        ):
            items = quest.get(field)
            if not isinstance(items, list):
                continue
            kept = []
            for item in items:
                if isinstance(item, dict) and _point_in_death_area(
                    item.get("position"), avoid_positions, radius_yards=radius_yards
                ):
                    remember(quest_id, item)
                else:
                    kept.append(item)
            quest[field] = kept
    return unsafe


def _advanced_search(report: dict) -> bool:
    result = report.get("result")
    progress = report.get("progress") or {}
    return (
        isinstance(result, dict)
        and result.get("result") == "searched_waypoint"
        and "position" in progress.get("changes", [])
        and not progress.get("oscillation")
    )


def analyze_stuck_episodes(
    episodes: list[dict],
    *,
    no_progress_runs: int = 4,
    repeated_policy_runs: int = 3,
    objective_stall_runs: int = 6,
    fallback_intent: str = "",
    active_objective: bool = False,
    death_events: list[dict] | None = None,
    death_loop_runs: int = 2,
) -> dict:
    """Summarize ineffective policy loops from this agent's own episode history."""
    episodes = list(episodes)
    latest = episodes[-1] if episodes else {}
    latest_report = latest.get("report") if isinstance(latest.get("report"), dict) else {}

    consecutive_no_progress = 0
    for episode in reversed(episodes):
        if _episode_progress_changed(episode, active_objective=active_objective) is not False:
            break
        consecutive_no_progress += 1

    repetitions = 0
    latest_fingerprint = str(latest.get("policy_fingerprint") or "")
    if latest_fingerprint:
        for episode in reversed(episodes):
            if episode.get("policy_fingerprint") != latest_fingerprint:
                break
            if _episode_progress_changed(episode, active_objective=active_objective) is not False:
                break
            repetitions += 1

    repeated_policy = repetitions >= max(1, repeated_policy_runs)
    no_progress = consecutive_no_progress >= max(1, no_progress_runs)
    recent_deaths = []
    if death_events:
        for event in death_events:
            if not isinstance(event, dict):
                continue
            position = event.get("position")
            recent_deaths.append(
                {
                    key: value
                    for key, value in {
                        "turn": event.get("turn"),
                        "map": event.get("map"),
                        "position": position if isinstance(position, list) else None,
                        "intent": _clip_text(str(event.get("intent") or ""), 160),
                    }.items()
                    if value not in (None, "", [])
                }
            )
    else:
        for episode in episodes:
            if not _episode_died(episode):
                continue
            report = episode.get("report") if isinstance(episode.get("report"), dict) else {}
            progress = report.get("progress") if isinstance(report.get("progress"), dict) else {}
            recent_deaths.append(
                {
                    "turn": episode.get("turn"),
                    "map": progress.get("end_map"),
                    "position": progress.get("end_position"),
                    "intent": _clip_text(str(episode.get("intent") or ""), 160),
                }
            )
    death_loop = len(recent_deaths) >= max(1, death_loop_runs)
    stuck = repeated_policy or no_progress or death_loop
    objective_no_progress = 0
    if active_objective:
        for episode in reversed(episodes):
            report = episode.get("report")
            progress = report.get("progress") if isinstance(report, dict) else None
            if not isinstance(progress, dict) or not isinstance(progress.get("changed"), bool):
                break
            changes = set(progress.get("changes") or [])
            if progress["changed"] and changes & {"map", "quest_log", "inventory", "revived"}:
                break
            objective_no_progress += 1
    objective_stalled = objective_no_progress >= max(1, objective_stall_runs)
    last_progress = latest_report.get("progress")
    suggestions = []
    if death_loop:
        suggestions.append(
            f"This character died {len(recent_deaths)} times recently. Dying is not progress: "
            "compare the recorded death positions, attackers and previous policy, and do not "
            "repeat the same route or encounter unchanged. Before returning from a policy, "
            "resolve nearby hostiles or move to safety so the character does not stand idle "
            "during model inference."
        )
        suggestions.append(
            "Update the work_plan or switch to its fallback with a different approach: safer "
            "targets, a different route, more health preparation, or avoiding the hostile "
            "cluster until the character is stronger. If the active objective is inside that "
            "danger area, set it aside temporarily and look for other visible quest givers, "
            "turn-ins or safer targets first."
        )
    if stuck:
        if repeated_policy:
            suggestions.append(
                "This policy repeated without observed progress. Check what changed in the world "
                "before deciding whether to retry or change the approach."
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
        elif active_objective:
            suggestions.append(
                "Movement alone has not advanced your active quests. Use g.quest_targets or the "
                "objective text to target the required creature or NPC instead of only moving."
            )
        suggestions.append(
            "Verify the new policy by its report.progress changes: map, position, quest_log, xp "
            "or inventory."
        )
    if objective_stalled and _advanced_search(latest_report):
        suggestions.append(
            "Your last waypoint moved the search forward. Continue along the quest's directions "
            "while they still apply and check for the target after each step."
        )
    elif objective_stalled:
        suggestions.append(
            f"The last {objective_no_progress} policy runs did not change the active quest log or "
            "inventory. Inspect what your current policy actually does, compare its action results "
            "with the quest objective, and test a different approach; repeated kills or movement "
            "alone are not objective progress."
        )

    return {
        "stuck": stuck,
        "consecutive_no_progress": consecutive_no_progress,
        "repeated_policy": repeated_policy,
        "policy_repetitions": repetitions,
        "death_loop": death_loop,
        "recent_death_count": len(recent_deaths),
        "recent_deaths": recent_deaths[-4:],
        "objective_stalled": objective_stalled,
        "objective_no_progress": objective_no_progress,
        "last_intent": str(latest.get("intent") or fallback_intent)[:1000],
        "last_report": str(latest_report.get("reason", ""))[:64],
        "last_progress": last_progress if isinstance(last_progress, dict) else None,
        "suggestions": suggestions,
    }


def is_quest_giver_candidate(observation: dict) -> bool:
    kind = observation.get("type")
    if kind == "creature":
        return bool(int(observation.get("npc_flags") or 0) & 2)
    if kind == "gameobject":
        return observation.get("gameobject_type") == 2
    return False


def _guid_key(value: object) -> str:
    if isinstance(value, int):
        return f"0x{value:016x}"
    text = str(value).lower()
    if text.startswith("0x"):
        try:
            return f"0x{int(text, 16):016x}"
        except ValueError:
            return text
    return text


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
    direction_hints = _quest_direction_hints(info)
    if direction_hints:
        compact["direction_hints"] = direction_hints
    return compact


def _objective_progress(status: dict, info: dict, client) -> list[dict]:
    """Pair quest objective requirements with observed counts and client-known labels."""
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return []
    counts = status.get("counts") or []
    inferred_labels = _inferred_objective_labels(info)
    creature_names = getattr(client, "_creature_names", {}) or {}
    item_info = getattr(client, "_item_info", {}) or {}
    nearby_names = {
        obj.entry: obj.name
        for obj in client.objects.objects.values()
        if obj.kind == "creature" and obj.entry and obj.name
    }
    progress = []
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        creature_id = int(objective.get("creature_id") or 0)
        kill_required = int(objective.get("kill_count") or 0)
        item_id = int(objective.get("required_item_id") or 0)
        item_required = int(objective.get("required_item_count") or 0)
        if not kill_required and not item_required:
            continue
        label = ""
        if creature_id:
            label = (
                creature_names.get(creature_id)
                or nearby_names.get(creature_id, "")
                or inferred_labels.get(index, "")
            )
        if item_id and not label:
            label = item_info.get(item_id, {}).get("name", "") or inferred_labels.get(
                index, ""
            )
        required = kill_required or item_required
        current = int(counts[index] or 0) if index < len(counts) else 0
        progress.append(
            {
                "index": index,
                "kind": "kill" if kill_required else "item",
                "creature_id": creature_id,
                "item_id": item_id,
                "label": label,
                "current": current if not required else min(current, required),
                "required": required,
                "remaining": max(0, required - current),
                "complete": current >= required,
            }
        )
    return progress


_NUMERIC_TARGET_PATTERN = re.compile(
    r"\b(?P<count>\d+)\s+(?P<phrase>[A-Z][A-Za-z'’-]*(?:\s+[A-Z][A-Za-z'’-]*){0,3})"
)


def _inferred_objective_labels(info: dict) -> dict[int, str]:
    """Match client-received objective counts to target or item names in quest text."""
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return {}
    texts = []
    objective_text = info.get("objective_text")
    if isinstance(objective_text, str) and objective_text.strip():
        texts.append(objective_text)
    for line in info.get("objective_texts") or []:
        if isinstance(line, str) and line.strip():
            texts.append(line)
    candidates = []
    for text in texts:
        for match in _NUMERIC_TARGET_PATTERN.finditer(text):
            count = int(match.group("count"))
            phrase = match.group("phrase").strip(" -'’")
            if count > 0 and phrase and len(phrase) <= 80:
                candidates.append((count, phrase))
    labels: dict[int, str] = {}
    used: set[int] = set()
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        kill_count = int(objective.get("kill_count") or 0)
        item_count = int(objective.get("required_item_count") or 0)
        required = kill_count or item_count
        if required <= 0:
            continue
        for candidate_index, (count, phrase) in enumerate(candidates):
            if candidate_index in used or count != required:
                continue
            labels[index] = phrase
            used.add(candidate_index)
            break
    return labels


def _target_phrase_pattern(name: str) -> re.Pattern | None:
    tokens = re.findall(r"[a-z0-9]+", str(name or "").casefold())
    if not tokens:
        return None
    last = tokens[-1]
    if len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
        tokens[-1] = last[:-1]
    phrase = r"\s+".join(re.escape(token) for token in tokens)
    return re.compile(rf"\b{phrase}(?:s|es)?\b", re.IGNORECASE)


def _quest_knowledge_entry(quest_id: int, info: dict) -> dict:
    """Store the compact quest text needed to recognize stale historical targets."""
    inferred_labels = _inferred_objective_labels(info)
    objectives = []
    for index, objective in enumerate((info.get("objectives") or [])[:4]):
        if not isinstance(objective, dict):
            continue
        creature_id = int(objective.get("creature_id") or 0)
        kill_count = int(objective.get("kill_count") or 0)
        item_id = int(objective.get("required_item_id") or 0)
        item_count = int(objective.get("required_item_count") or 0)
        if not (creature_id or kill_count or item_id or item_count):
            continue
        objectives.append(
            {
                "index": index,
                "creature_id": creature_id,
                "kill_count": kill_count,
                "item_id": item_id,
                "item_count": item_count,
                "inferred_label": inferred_labels.get(index, ""),
            }
        )
    speak_with = [
        _clip_text(str(name).strip(), 120)
        for name in (
            info.get("speak_with") or quest_target_summary(info).get("speak_with") or []
        )
        if str(name).strip()
    ][:6]
    return {
        "quest_id": int(quest_id),
        "title": _clip_text(str(info.get("title") or ""), 200),
        "objective_text": _clip_text(str(info.get("objective_text") or ""), 600),
        "details": _clip_text(str(info.get("details") or ""), 800),
        "objectives": objectives,
        "speak_with": list(dict.fromkeys(speak_with)),
    }


_QUEST_COMPASS_PATTERN = re.compile(
    r"\b(northwest|northeast|southwest|southeast|north|south|east|west|"
    r"northern|southern|eastern|western)\b",
    re.IGNORECASE,
)
_QUEST_COMPASS_ALIASES = {
    "northern": "north",
    "southern": "south",
    "eastern": "east",
    "western": "west",
}


def _quest_direction_hints(info: dict) -> list[str]:
    hints = []
    for key in ("objective_text", "details", "end_text"):
        text = info.get(key)
        if not isinstance(text, str):
            continue
        for match in _QUEST_COMPASS_PATTERN.finditer(text):
            raw = match.group(1).lower()
            direction = _QUEST_COMPASS_ALIASES.get(raw, raw)
            if direction not in hints:
                hints.append(direction)
    return hints[:4]


MAX_FULL_QUEST_ENTRIES = 4
MAX_FULL_QUEST_LOG_CHARS = 10_000


def _reward_items(raw_rewards: object, client, *, limit: int) -> list[dict]:
    if not isinstance(raw_rewards, list):
        return []
    item_info = getattr(client, "_item_info", {}) or {}
    rewards = []
    for reward in raw_rewards[:limit]:
        if not isinstance(reward, dict):
            continue
        item_id = int(reward.get("item") or 0)
        count = int(reward.get("item_count") or 0)
        if not item_id or count <= 0:
            continue
        entry = {"item_id": item_id, "count": count}
        name = item_info.get(item_id, {}).get("name")
        if name:
            entry["name"] = _clip_text(name, 80)
        rewards.append(entry)
    return rewards


def full_quest_log_entry(quest_id: int, status: dict | None, info: dict, client) -> dict:
    """Serialize one active quest from the client's own quest-info response."""
    status = status if isinstance(status, dict) else {}
    entry = {
        "quest_id": int(quest_id),
        "title": _clip_text(str(info.get("title") or ""), 200),
        "quest_level": int(info.get("quest_level") or 0),
        "objective_text": _clip_text(str(info.get("objective_text") or ""), 1_000),
        "objectives": _objective_progress(status, info, client),
        "complete": bool(status.get("complete")),
    }
    direction_hints = _quest_direction_hints(info)
    if direction_hints:
        entry["direction_hints"] = direction_hints
    for key in ("zone_or_sort",):
        value = info.get(key)
        if isinstance(value, (int, float)):
            entry[key] = int(value)
    details = _clip_text(str(info.get("details") or "").strip(), 1_600)
    if details:
        entry["details"] = details
    end_text = _clip_text(str(info.get("end_text") or "").strip(), 800)
    if end_text:
        entry["end_text"] = end_text
    objective_lines = [
        _clip_text(str(line).strip(), 300)
        for line in (info.get("objective_texts") or [])[:4]
        if str(line).strip()
    ]
    if objective_lines:
        entry["objective_lines"] = objective_lines

    rewards: dict[str, object] = {}
    money = int(info.get("money_reward") or 0)
    if money:
        rewards["money_copper"] = money
    max_money = int(info.get("max_level_money_reward") or 0)
    if max_money and max_money != money:
        rewards["max_level_money_copper"] = max_money
    items = _reward_items(info.get("rewards"), client, limit=4)
    if items:
        rewards["items"] = items
    choice_items = _reward_items(info.get("choice_rewards"), client, limit=6)
    if choice_items:
        rewards["choice_items"] = choice_items
    spell = int(info.get("reward_spell") or 0)
    if spell:
        rewards["spell_id"] = spell
    # Vanilla quest-info responses do not carry the XP reward. Preserve it only
    # if a server/update does send it; observed XP is recorded on quest_rewarded.
    experience = int(info.get("experience_reward") or info.get("reward_xp") or 0)
    if experience:
        rewards["experience"] = experience
    if rewards:
        entry["rewards"] = rewards

    next_quest = int(info.get("next_quest_in_chain") or 0)
    if next_quest:
        entry["next_quest_in_chain"] = next_quest
    source_item = int(info.get("source_item_id") or 0)
    if source_item:
        entry["source_item_id"] = source_item
    rep_faction = int(info.get("reputation_objective_faction") or 0)
    rep_value = int(info.get("reputation_objective_value") or 0)
    if rep_faction and rep_value:
        entry["reputation"] = {"faction_id": rep_faction, "value": rep_value}
    point_map = int(info.get("point_map_id") or 0)
    point = info.get("position") or {}
    if point_map or any(isinstance(point.get(axis), (int, float)) for axis in ("x", "y")):
        x = float(point.get("x") or 0.0)
        y = float(point.get("y") or 0.0)
        if point_map or x or y:
            entry["map_point"] = {"map": point_map, "x": round(x, 1), "y": round(y, 1)}
    return entry


def _full_quest_log_entries(
    quest_log: dict, full_quests: dict, client,
    *, limit: int = MAX_FULL_QUEST_ENTRIES,
    max_chars: int = MAX_FULL_QUEST_LOG_CHARS,
) -> list[dict]:
    ordered = sorted(
        quest_log,
        key=lambda quest_id: (bool((quest_log.get(quest_id) or {}).get("complete")), int(quest_id)),
    )
    entries = []
    used = 0
    for quest_id in ordered:
        info = full_quests.get(quest_id)
        if not isinstance(info, dict):
            continue
        entry = full_quest_log_entry(quest_id, quest_log.get(quest_id), info, client)
        size = len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        if len(entries) >= max(0, int(limit)) or (entries and used + size > max_chars):
            break
        entries.append(entry)
        used += size
    return entries


def _literal_int_collection(node) -> list[int] | None:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, int) and not isinstance(node.value, bool):
            return [node.value]
        return None
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values = []
        for element in node.elts:
            if (
                isinstance(element, ast.Constant)
                and isinstance(element.value, int)
                and not isinstance(element.value, bool)
            ):
                values.append(element.value)
                continue
            return None
        return values
    return None


def _objective_target_conflict(
    source: str,
    params: dict | None,
    active_quests: list[dict] | None,
) -> dict | None:
    """Reject target filters that still include an already-completed kill objective."""
    if not isinstance(source, str) or not active_quests:
        return None
    remaining: dict[int, dict] = {}
    completed: dict[int, dict] = {}
    for quest in active_quests:
        if not isinstance(quest, dict):
            continue
        progress = [
            objective
            for objective in (quest.get("objective_progress") or [])
            if isinstance(objective, dict)
        ]
        incomplete = [
            objective
            for objective in progress
            if objective.get("kind") == "kill"
            and objective.get("creature_id")
            and objective.get("complete") is False
        ]
        if not incomplete:
            continue
        for objective in incomplete:
            creature_id = int(objective["creature_id"])
            remaining[creature_id] = {
                "quest_id": quest.get("quest_id"),
                "creature_id": creature_id,
                "label": objective.get("label", ""),
                "current": objective.get("current"),
                "required": objective.get("required"),
                "remaining": objective.get("remaining"),
            }
        for objective in progress:
            if (
                objective.get("kind") == "kill"
                and objective.get("creature_id")
                and objective.get("complete") is True
            ):
                creature_id = int(objective["creature_id"])
                completed[creature_id] = {
                    "quest_id": quest.get("quest_id"),
                    "creature_id": creature_id,
                    "label": objective.get("label", ""),
                    "current": objective.get("current"),
                    "required": objective.get("required"),
                    "remaining": 0,
                }
    completed = {
        creature_id: info
        for creature_id, info in completed.items()
        if creature_id not in remaining
    }
    if not completed:
        return None
    completed_names = {
        str(info.get("label") or "").casefold(): info
        for info in completed.values()
        if str(info.get("label") or "").strip()
    }
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    param_ids: dict[str, set[int]] = {}
    for key, value in (params or {}).items():
        if (
            isinstance(value, (list, tuple, set))
            and value
            and all(isinstance(item, int) and not isinstance(item, bool) for item in value)
        ):
            param_ids[str(key)] = {int(item) for item in value}
    assignments: dict[str, set[int]] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            values = _literal_int_collection(node.value)
            if values is not None:
                assignments[node.targets[0].id] = set(values)

    def resolve(node) -> set[int]:
        values = _literal_int_collection(node)
        if values is not None:
            return set(values)
        if isinstance(node, ast.Name):
            return assignments.get(node.id) or param_ids.get(node.id) or set()
        return set()

    conflicting_ids: set[int] = set()
    conflicting_names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr in ("nearest", "nearby")
        ):
            continue
        for keyword in node.keywords:
            if keyword.arg == "entry":
                conflicting_ids.update(resolve(keyword.value) & set(completed))
            elif keyword.arg == "name":
                value = keyword.value
                if (
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and value.value.casefold() in completed_names
                ):
                    conflicting_names.append(value.value)
    if not conflicting_ids and not conflicting_names:
        return None
    matched = [completed[creature_id] for creature_id in sorted(conflicting_ids)]
    seen_ids = set(conflicting_ids)
    for name in conflicting_names:
        info = completed_names[name.casefold()]
        if info["creature_id"] not in seen_ids:
            matched.append(info)
            seen_ids.add(info["creature_id"])
    return {
        "completed": matched,
        "remaining": [remaining[creature_id] for creature_id in sorted(remaining)],
    }


def _literal_string(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _item_world_target_conflict(
    source: str,
    params: dict | None,
    active_quests: list[dict] | None,
) -> dict | None:
    """Reject inventory-item ids/names passed to world-observation APIs."""
    if not isinstance(source, str) or not active_quests:
        return None
    items: list[dict] = []
    for quest in active_quests:
        if not isinstance(quest, dict) or quest.get("complete"):
            continue
        for objective in quest.get("objective_progress") or []:
            if not isinstance(objective, dict) or objective.get("complete") is not False:
                continue
            if objective.get("kind") != "item":
                continue
            item_id = objective.get("item_id")
            label = str(objective.get("label") or "").strip()
            if not item_id and not label:
                continue
            items.append(
                {
                    "quest_id": quest.get("quest_id"),
                    "item_id": item_id,
                    "label": label,
                }
            )
    if not items:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    string_values: dict[str, str] = {}
    for key, value in (params or {}).items():
        if isinstance(value, str):
            string_values[str(key)] = value
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            value = _literal_string(node.value)
            if value is not None:
                string_values[node.targets[0].id] = value

    def names(node) -> set[str]:
        value = _literal_string(node)
        if value is not None:
            return {value.casefold()}
        if isinstance(node, ast.Name) and node.id in string_values:
            return {string_values[node.id].casefold()}
        return set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr in ("nearest", "nearby", "sightings")
        ):
            continue
        for keyword in node.keywords:
            if keyword.arg in ("item_id", "required_item_id", "item"):
                return {**items[0], "query": f"g.{func.attr}({keyword.arg}=...)"}
            if keyword.arg != "name":
                continue
            queried = names(keyword.value)
            for item in items:
                if item["label"] and item["label"].casefold() in queried:
                    return {**item, "query": f"g.{func.attr}(name=...)"}
    return None


def _literal_int_value(node) -> int | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    ):
        return node.value
    return None


def _spell_cast_conflict(
    source: str,
    params: dict | None,
    learned_spells: set[int] | None,
) -> dict | None:
    """Reject literals the client's observed spellbook marks as passive/placeholder."""
    if not isinstance(source, str) or not learned_spells:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    assigned_ints: dict[str, int] = {}
    for key, value in (params or {}).items():
        if isinstance(value, int) and not isinstance(value, bool):
            assigned_ints[str(key)] = value
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            value = _literal_int_value(node.value)
            if value is not None:
                assigned_ints[node.targets[0].id] = value

    def spell_ids(node) -> set[int]:
        value = _literal_int_value(node)
        if value is not None:
            return {value}
        if isinstance(node, ast.Name) and node.id in assigned_ints:
            return {assigned_ints[node.id]}
        return set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "g"
            and func.attr == "cast"
        ):
            continue
        argument = node.args[0] if node.args else None
        if argument is None:
            for keyword in node.keywords:
                if keyword.arg in ("spell", "spell_id", "id"):
                    argument = keyword.value
                    break
        if argument is None:
            continue
        requested_ids = spell_ids(argument)
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            requested = argument.value.strip()
            if requested.isdigit():
                requested_ids = {int(requested)}
            else:
                matches = [
                    entry
                    for entry in describe_spells(sorted(learned_spells))
                    if str(entry.get("name") or "").strip().casefold()
                    == requested.casefold()
                ]
                if not matches:
                    return {
                        "spell_id": argument.value,
                        "name": argument.value,
                        "passive": None,
                        "reason": "not_spell_id",
                    }
                if len(matches) > 1:
                    return {
                        "spell_id": argument.value,
                        "name": argument.value,
                        "passive": None,
                        "reason": "ambiguous_spell_name",
                    }
                requested_ids = {int(matches[0]["id"])}
        for spell_id in requested_ids:
            metadata = next(iter(describe_spells([spell_id])), {})
            name = str(metadata.get("name") or "")
            passive = metadata.get("passive")
            description = str(metadata.get("description") or "").strip()
            reason = None
            if spell_id not in learned_spells:
                reason = "not_in_spellbook"
            elif passive is True:
                reason = "passive_spell"
            elif name and not description:
                reason = "no_effect_description"
            if reason:
                return {
                    "spell_id": spell_id,
                    "name": name,
                    "passive": passive,
                    "reason": reason,
                }
    return None


def _stalled_dialog_continuation_conflict(
    source: str,
    active_quests: list[dict] | None,
    last_report: dict | None,
) -> dict | None:
    """Reject a repeat talk_to immediately after an already-observed quest dialog."""
    if not isinstance(source, str) or not isinstance(last_report, dict):
        return None
    if str(last_report.get("reason") or "").lower() != "finished":
        return None
    result = last_report.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            return None
    if not isinstance(result, dict):
        return None
    dialog_kind = str(result.get("dialog_kind") or result.get("kind") or "").lower()
    if dialog_kind not in (
        "gossip",
        "quest_list",
        "quest_details",
        "offer_reward",
        "request_items",
    ):
        return None
    active_ids = {
        quest.get("quest_id")
        for quest in (active_quests or [])
        if isinstance(quest, dict) and quest.get("quest_id") is not None
    }
    offered = _quest_offer_ids(result)
    active_offers = [quest_id for quest_id in offered if quest_id in active_ids]
    fresh_offers = [quest_id for quest_id in offered if quest_id not in active_ids]
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "g"
    }
    if dialog_kind == "offer_reward" and "choose_reward" not in called:
        return {"dialog_kind": dialog_kind, "active_quest_ids": active_offers}
    if dialog_kind == "request_items" and not (
        {"request_reward", "complete_quest", "choose_reward"} & called
    ):
        return {"dialog_kind": dialog_kind, "active_quest_ids": active_offers}
    if active_offers and not (
        {"complete_quest", "request_reward", "choose_reward"} & called
    ):
        return {
            "dialog_kind": dialog_kind,
            "active_quest_ids": active_offers,
            "fresh_offer_ids": fresh_offers,
        }
    if not active_offers and fresh_offers and "accept_quest" not in called:
        return {
            "dialog_kind": dialog_kind,
            "fresh_offer_ids": fresh_offers,
        }
    return None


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
    choices = dialog.get("choice_item_rewards")
    if isinstance(choices, list):
        compact["choice_item_rewards"] = [
            {"index": index, "item": choice.get("item"), "item_count": choice.get("item_count")}
            for index, choice in enumerate(choices)
        ]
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


def compact_policy_report(
    report: dict | None,
    *,
    result_chars: int = 500,
    error_chars: int = 800,
    max_failures: int = 3,
    max_logs: int = 2,
) -> dict | None:
    if not isinstance(report, dict):
        return None
    result = report.get("result")
    if isinstance(result, str):
        compact_result = _clip_text(result, result_chars)
    elif result is not None:
        compact_result = _clip_text(
            json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str),
            result_chars,
        )
    else:
        compact_result = None
    failures = []
    raw_failures = list(report.get("failed_actions") or [])
    raw_failures = raw_failures[-max_failures:] if max_failures > 0 else []
    for failure in raw_failures:
        if isinstance(failure, dict):
            failures.append(
                {
                    "action": _clip_text(failure.get("action", ""), 64),
                    "reason": _clip_text(failure.get("reason", ""), 160),
                }
            )
    raw_logs = list(report.get("logs") or [])
    raw_logs = raw_logs[-max_logs:] if max_logs > 0 else []
    compact = {
        "reason": _clip_text(report.get("reason", ""), 64),
        "detail": _clip_text(report.get("detail", ""), 240),
        "error": _clip_text(report.get("error") or "", error_chars) or None,
        "result": compact_result,
        "progress": report.get("progress"),
        "failed_actions": failures,
        "logs": [_clip_text(line, 200) for line in raw_logs],
    }
    execution = report.get("execution")
    if isinstance(execution, dict):
        compact_execution = {
            key: execution[key]
            for key in ("skill", "saved_skill", "revises_turn")
            if execution.get(key) is not None
        }
        if compact_execution:
            compact["execution"] = compact_execution
    return compact


def _compact_episode_observation(summary: object) -> dict | None:
    if not isinstance(summary, dict):
        return None
    counts = summary.get("counts")
    counts = counts if isinstance(counts, dict) else {}
    preferred_kinds = (
        "quest_accepted",
        "quest_complete",
        "quest_kill",
        "quest_item",
        "quest_rewarded",
        "dialog",
        "dialog_closed",
        "xp_gained",
        "item_changed",
        "melee",
        "spell_launched",
        "action_failed",
        "move_failed",
        "move_finished",
        "action_sent",
        "agent_turn",
        "area_discovered",
        "model_reply_rejected",
    )
    ordered = [
        (kind, (counts or {}).get(kind))
        for kind in preferred_kinds
        if isinstance(counts.get(kind), (int, float))
    ]
    ordered.extend(
        (kind, count)
        for kind, count in counts.items()
        if kind not in preferred_kinds and isinstance(count, (int, float))
    )
    compact_counts = {str(kind): int(count) for kind, count in ordered[:12]}
    return {
        "event_count": int(summary.get("event_count") or 0),
        "counts": compact_counts,
        "say_count": len(summary.get("say") or []),
        "notable_event_count": len(summary.get("notable_events") or []),
    }


def _bounded_memory_context(
    items: list[dict], *, limit: int, chars: int
) -> list[dict]:
    """Keep the most recent unique memories within the fixed context budget."""
    if limit <= 0 or chars <= 0:
        return []
    memories = []
    seen = set()
    for item in reversed(items):
        text = _clip_text(item.get("text", ""), chars)
        if not text or text in seen:
            continue
        seen.add(text)
        memories.append({**item, "text": text})
        if len(memories) >= limit:
            break
    memories.reverse()
    return memories


def _active_quest_details(client_state: dict, active_quests: list[dict]) -> dict:
    """Retain client-received objective directions for active and offered quests."""
    quests = client_state.get("quests") or {}
    wanted = {str(quest.get("quest_id")) for quest in active_quests}
    wanted.update(str(quest_id) for quest_id in client_state.get("current_quest_offers") or [])
    return {
        str(quest_id): info
        for quest_id, info in quests.items()
        if str(quest_id) in wanted and isinstance(info, dict)
    }


def _reflection_current_state(client_state: dict) -> dict:
    """Keep the reflection's current observations compact and spatial-relevant."""
    me = client_state.get("me") or {}
    nearby = client_state.get("nearby") or []
    spellbook = [
        {
            key: spell.get(key)
            for key in ("id", "name", "rank", "passive", "power_type", "power_cost")
            if key in spell
        }
        for spell in (me.get("spellbook") or [])[:24]
        if isinstance(spell, dict)
    ]
    compact_nearby = [
        {
            key: unit[key]
            for key in (
                "guid",
                "type",
                "name",
                "entry",
                "position",
                "distance",
                "alive",
                "lootable",
                "level",
                "npc_flags",
                "quest_status",
                "quest_marker",
            )
            if key in unit
        }
        for unit in nearby[:12]
        if isinstance(unit, dict)
    ]
    return {
        "me": {
            key: me[key]
            for key in (
                "guid",
                "name",
                "level",
                "map",
                "position",
                "health",
                "max_health",
                "dead",
                "attacking",
                "xp",
                "money",
            )
            if key in me
        }
        | {"spellbook": spellbook},
        "quest_log": client_state.get("quest_log") or {},
        "visible_quest_givers": client_state.get("visible_quest_givers") or [],
        "current_quest_offers": client_state.get("current_quest_offers") or [],
        "dialog": client_state.get("dialog"),
        "nearby": compact_nearby,
        "inventory_details": client_state.get("inventory_details") or {},
        "party": client_state.get("party"),
        "mails": [
            {
                "sender": _clip_text(mail.get("sender_name", ""), 80),
                "subject": _clip_text(mail.get("subject", ""), 160),
            }
            for mail in (client_state.get("mails") or [])[-5:]
            if isinstance(mail, dict)
        ],
    }


def _compact_model_map_view(map_view: dict, *, max_route: int = 12) -> dict:
    """Remove duplicate projections while keeping the map evidence a model needs."""
    zone = dict(map_view.get("zone_map") or {})
    world = dict(map_view.get("world_map") or {})
    if isinstance(zone.get("visited_points"), list):
        zone["visited_points"] = zone["visited_points"][-max(1, int(max_route)) :]
    if isinstance(world.get("visited_points"), list):
        world["visited_points"] = world["visited_points"][
            -max(1, int(max_route) // 2) :
        ]
    for key, limit in (
        ("discovered_subzones", 16),
        ("subzones", 16),
        ("quest_sightings", 12),
    ):
        if isinstance(zone.get(key), list):
            zone[key] = zone[key][:limit]
    for key, limit in (
        ("discovered_zone_locations", 16),
        ("quest_sightings", 12),
    ):
        if isinstance(world.get(key), list):
            world[key] = world[key][:limit]
    minimap = map_view.get("minimap") or {}
    return {
        "map": map_view.get("map"),
        "position": map_view.get("position"),
        "location": map_view.get("location"),
        "discovered_areas": (map_view.get("discovered_areas") or [])[:20],
        "discovered_zones": (map_view.get("discovered_zones") or [])[:20],
        "minimap": {
            key: minimap.get(key)
            for key in ("orientation", "center")
            if key in minimap
        },
        "zone_map": zone,
        "world_map": world,
    }


def _prompt_context_char_budget(
    *,
    model_input_tokens: int,
    base_system_chars: int,
    dynamic_system_chars: int = 0,
) -> int:
    """Return a conservative structured-context character budget.

    Models truncate oversized prompts silently or with a warning, which can drop
    the response schema or the current-state tail. Budget the fixed instructions
    and structured context separately so the controller stays inside the input
    window and removes redundant history before the provider drops required state.
    """
    base_tokens = max(0, int(base_system_chars)) / PROMPT_PROSE_CHARS_PER_TOKEN
    dynamic_tokens = (
        max(0, int(dynamic_system_chars)) / PROMPT_DYNAMIC_CHARS_PER_TOKEN
    )
    remaining = max(0.0, float(model_input_tokens) - base_tokens - dynamic_tokens)
    return max(1_000, int(remaining * PROMPT_STRUCTURED_CHARS_PER_TOKEN))


def _cap_list(container, key: str, limit: int, *, tail: bool = False) -> bool:
    if not isinstance(container, dict):
        return False
    value = container.get(key)
    if not isinstance(value, list) or len(value) <= limit:
        return False
    container[key] = value[-limit:] if tail else value[:limit]
    return True


def _cap_nested_lists(container, key: str, limit: int) -> bool:
    if not isinstance(container, dict):
        return False
    nested = container.get(key)
    if not isinstance(nested, dict):
        return False
    changed = False
    for value in nested.values():
        if isinstance(value, list) and len(value) > limit:
            del value[limit:]
            changed = True
    return changed


def _compact_prompt_context(context: dict, max_chars: int) -> tuple[dict, list[str]]:
    """Fit redundant history into the prompt budget without dropping live truth."""
    current = copy.deepcopy(context)
    limit = max(1_000, int(max_chars) - 320)  # reserve space for compaction metadata

    def encoded_size() -> int:
        return len(json.dumps(current, ensure_ascii=False))

    if encoded_size() <= limit:
        return current, []

    steps: list[str] = []

    def compact(label: str, mutate) -> bool:
        nonlocal current
        changed = mutate(current)
        if changed:
            steps.append(label)
        return changed and encoded_size() <= limit

    def observations_trim(events: int, failed: int) -> bool:
        summary = ((current.get("observations") or {}).get("summary") or {})
        return (
            _cap_list(summary, "notable_events", events, tail=True)
            | _cap_list(summary, "failed_observations", failed, tail=True)
        )

    def sightings_trim(client: int, situation: int, route: int, per_quest: int) -> bool:
        changed = False
        state = current.get("client_state") or {}
        if isinstance(state, dict):
            spatial = state.get("spatial") or {}
            if isinstance(spatial, dict):
                changed |= _cap_list(spatial, "recent_creature_sightings", client)
                changed |= _cap_list(spatial, "recent_waypoints", route)
                changed |= _cap_nested_lists(spatial, "quest_sightings", per_quest)
        summary = current.get("situation") or {}
        if isinstance(summary, dict):
            changed |= _cap_list(summary, "recent_creature_sightings", situation)
            changed |= _cap_list(summary, "recent_route_waypoints", route)
        return changed

    def map_trim(route: int, subzones: int, sightings: int, world_locations: int) -> bool:
        map_view = current.get("map_view") or {}
        if not isinstance(map_view, dict):
            return False
        changed = False
        zone = map_view.get("zone_map") or {}
        world = map_view.get("world_map") or {}
        if isinstance(zone, dict):
            changed |= _cap_list(zone, "visited_points", route, tail=True)
            changed |= _cap_list(zone, "discovered_subzones", subzones)
            changed |= _cap_list(zone, "subzones", subzones)
            changed |= _cap_list(zone, "quest_sightings", sightings)
        if isinstance(world, dict):
            changed |= _cap_list(world, "visited_points", max(1, route // 2), tail=True)
            changed |= _cap_list(world, "discovered_zone_locations", world_locations)
            changed |= _cap_list(world, "quest_sightings", sightings)
        return changed

    def trim_quest_duplicates() -> bool:
        state = current.get("client_state") or {}
        quests = state.get("quests") if isinstance(state, dict) else None
        if not isinstance(quests, dict):
            return False
        changed = False
        for info in quests.values():
            if not isinstance(info, dict):
                continue
            for field in (
                "details",
                "completion_text",
                "objective_lines",
                "reward_items",
                "choice_reward_items",
            ):
                if field in info:
                    info.pop(field, None)
                    changed = True
        return changed

    def trim_situation_duplicates() -> bool:
        situation = current.get("situation")
        if not isinstance(situation, dict):
            return False
        changed = _cap_list(situation, "recent_outcomes", 3, tail=True)
        for quest in situation.get("active_quests") or []:
            if not isinstance(quest, dict):
                continue
            for field in (
                "objective_text",
                "objective_lines",
                "direction_hints",
                "related_area_sightings",
            ):
                if field in quest:
                    quest.pop(field, None)
                    changed = True
        return changed

    def trim_quest_log_text(chars: int) -> bool:
        entries = current.get("quest_log_entries")
        if not isinstance(entries, list):
            return False
        changed = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for field in ("details", "completion_text"):
                value = entry.get(field)
                if isinstance(value, str) and len(value) > chars:
                    entry[field] = value[:chars]
                    changed = True
        return changed

    def trim_client_payload() -> bool:
        state = current.get("client_state")
        if not isinstance(state, dict):
            return False
        changed = _cap_list(state, "mails", 2, tail=True)
        changed |= _cap_list(state, "party", 6)
        inventory = state.get("inventory_details") or {}
        if isinstance(inventory, dict):
            changed |= _cap_list(inventory, "items", 40)
            changed |= _cap_list(inventory, "equipment", 19)
        return changed

    def drop_optional_sections() -> bool:
        changed = False
        for key in (
            "recent_episodes",
            "memories",
            "long_term_memories",
            "skills",
            "last_reflection",
            "stale_state_review",
            "last_policy_report",
            "last_policy",
        ):
            if key in current:
                current.pop(key, None)
                changed = True
        state = current.get("client_state")
        if isinstance(state, dict):
            for key in ("mails", "party", "raid_targets", "recent_attackers"):
                if key in state:
                    state.pop(key, None)
                    changed = True
            spatial = state.get("spatial")
            if isinstance(spatial, dict):
                for key in ("recent_creature_sightings", "recent_waypoints", "quest_sightings"):
                    if key in spatial:
                        spatial.pop(key, None)
                        changed = True
        return changed

    def pop_observations_events() -> bool:
        observations = current.get("observations")
        if not isinstance(observations, dict):
            return False
        summary = observations.get("summary")
        if not isinstance(summary, dict):
            return False
        changed = False
        for key in ("notable_events", "failed_observations"):
            if key in summary:
                summary.pop(key, None)
                changed = True
        return changed

    def prune_duplicate_state() -> bool:
        changed = False
        state = current.get("client_state")
        if isinstance(state, dict):
            for key in ("quests", "visible_quest_givers", "current_quest_offers", "mails"):
                if key in state:
                    state.pop(key, None)
                    changed = True
            spatial = state.get("spatial")
            if isinstance(spatial, dict):
                for key in ("recent_creature_sightings", "recent_waypoints", "quest_sightings"):
                    if key in spatial:
                        spatial.pop(key, None)
                        changed = True
        situation = current.get("situation")
        if isinstance(situation, dict):
            broken = bool(situation.get("broken_equipment"))
            for key in (
                "recent_creature_sightings",
                "recent_route_waypoints",
                "recent_outcomes",
                "visible_quest_givers",
                "known_vendors",
            ):
                if key in situation:
                    situation.pop(key, None)
                    changed = True
            if "known_repairers" in situation:
                if broken and situation.get("known_repairers"):
                    kept = situation["known_repairers"][:1]
                    if kept != situation["known_repairers"]:
                        situation["known_repairers"] = kept
                        changed = True
                else:
                    situation.pop("known_repairers", None)
                    changed = True
        return changed

    def core_situation_and_map() -> bool:
        changed = False
        situation = current.get("situation")
        if isinstance(situation, dict):
            keep = {
                "health",
                "active_quests",
                "likely_blocker",
                "visible_vendors",
                "visible_repairers",
                "known_repairers",
                "broken_equipment",
                "available_quest_givers",
                "current_quest_offers",
                "recent_attackers",
                "blocked_explore_headings",
                "recent_explore_headings",
                "recent_death_count",
            }
            for key in list(situation):
                if key not in keep:
                    situation.pop(key, None)
                    changed = True
            for quest in situation.get("active_quests") or []:
                if not isinstance(quest, dict):
                    continue
                keep_quest = {
                    key: value
                    for key, value in quest.items()
                    if key
                    in {
                        "quest_id",
                        "title",
                        "complete",
                        "objective_text",
                        "objective_progress",
                        "speak_with",
                        "direction_hints",
                    }
                }
                if keep_quest != quest:
                    quest.clear()
                    quest.update(keep_quest)
                    changed = True
        map_view = current.get("map_view")
        if isinstance(map_view, dict):
            zone = map_view.get("zone_map")
            world = map_view.get("world_map")
            for key in ("discovered_areas", "discovered_zones", "minimap"):
                if key in map_view:
                    map_view.pop(key, None)
                    changed = True
            if isinstance(zone, dict):
                keep_zone = {
                    key: value
                    for key, value in zone.items()
                    if key in {"name", "subzone", "bounds", "position"}
                }
                if keep_zone != zone:
                    zone.clear()
                    zone.update(keep_zone)
                    changed = True
            if isinstance(world, dict):
                keep_world = {
                    key: value
                    for key, value in world.items()
                    if key in {"continent", "bounds", "position"}
                }
                if keep_world != world:
                    world.clear()
                    world.update(keep_world)
                    changed = True
        return changed

    def compact_decision_brief() -> bool:
        brief = current.get("decision_brief")
        if not isinstance(brief, dict):
            return False
        changed = False
        for key in (
            "active_quests",
            "direction_hints",
            "reflection_followup",
            "observed_creature_matches",
            "visible_vendors",
            "known_vendors",
            "visible_repairers",
            "unsafe_recent_death_targets",
        ):
            if key in brief:
                brief.pop(key, None)
                changed = True
        if "known_repairers" in brief:
            if brief.get("broken_equipment") and brief.get("known_repairers"):
                kept = brief["known_repairers"][:1]
                if kept != brief["known_repairers"]:
                    brief["known_repairers"] = kept
                    changed = True
            else:
                brief.pop("known_repairers", None)
                changed = True
        if _cap_list(brief, "required_next", 3):
            changed = True
        diagnosis = brief.get("diagnosis")
        if isinstance(diagnosis, list) and len(diagnosis) > 1:
            brief["diagnosis"] = diagnosis[:1]
            changed = True
        instruction = brief.get("policy_instruction")
        if isinstance(instruction, str) and len(instruction) > 1000:
            brief["policy_instruction"] = instruction[:1000]
            changed = True
        return changed

    def minimal_model_context() -> bool:
        changed = False
        for key in (
            "situation",
            "map_view",
            "observations",
            "last_reflection",
            "unsafe_recent_death_targets",
        ):
            if key in current:
                current.pop(key, None)
                changed = True
        state = current.get("client_state")
        if isinstance(state, dict):
            keep = {
                "me",
                "nearby",
                "visible_vendors",
                "visible_repairers",
                "current_quest_offers",
                "quest_targets",
                "quest_log",
                "inventory",
                "dialog",
                "inventory_details",
                "spatial",
                "recent_attackers",
            }
            for key in list(state):
                if key not in keep:
                    state.pop(key, None)
                    changed = True
            spatial = state.get("spatial")
            if isinstance(spatial, dict):
                for key in list(spatial):
                    if key != "explored_area_flags":
                        spatial.pop(key, None)
                        changed = True
            changed |= _cap_list(state, "nearby", 6)
            inventory = state.get("inventory_details")
            if isinstance(inventory, dict):
                changed |= _cap_list(inventory, "items", 24)
        changed |= _cap_list(current, "active_quests", 3)
        changed |= _cap_list(current, "quest_log_entries", 4)
        return changed

    transformations = [
        (
            "recent_episodes_3",
            lambda c: _cap_list(c, "recent_episodes", 3, tail=True),
        ),
        ("observations_6", lambda _c: observations_trim(6, 3)),
        (
            "memories_skills",
            lambda c: _cap_list(c, "memories", 4, tail=True)
            | _cap_list(c, "long_term_memories", 5, tail=True)
            | _cap_list(c, "skills", 5),
        ),
        (
            "spatial_8",
            lambda c: sightings_trim(8, 8, 6, 2)
            | _cap_list((c.get("client_state") or {}), "nearby", 14)
            | map_trim(14, 12, 8, 12),
        ),
        (
            "recent_episodes_2",
            lambda c: _cap_list(c, "recent_episodes", 2, tail=True),
        ),
        ("observations_3", lambda _c: observations_trim(3, 2)),
        (
            "memories_skills_more",
            lambda c: _cap_list(c, "memories", 3, tail=True)
            | _cap_list(c, "long_term_memories", 3, tail=True)
            | _cap_list(c, "skills", 4),
        ),
        (
            "spatial_5",
            lambda c: sightings_trim(5, 5, 4, 1)
            | _cap_list((c.get("client_state") or {}), "nearby", 10)
            | map_trim(8, 10, 6, 8),
        ),
        ("quest_duplicates", lambda _c: trim_quest_duplicates()),
        ("situation_duplicates", lambda _c: trim_situation_duplicates()),
        (
            "recent_episodes_1",
            lambda c: _cap_list(c, "recent_episodes", 1, tail=True),
        ),
        ("observation_events_drop", lambda _c: pop_observations_events()),
        ("quest_text_compact", lambda _c: trim_quest_log_text(400)),
        (
            "client_payload_compact",
            lambda _c: trim_client_payload()
            | _cap_list((current.get("client_state") or {}), "nearby", 8),
        ),
        ("optional_sections_drop", lambda _c: drop_optional_sections()),
        ("duplicate_state_prune", lambda _c: prune_duplicate_state()),
        ("situation_and_map_core", lambda _c: core_situation_and_map()),
        ("decision_brief_core", lambda _c: compact_decision_brief()),
        ("minimal_model_context", lambda _c: minimal_model_context()),
    ]

    for label, mutate in transformations:
        if compact(label, mutate):
            break

    if steps:
        current["context_compaction"] = {
            "trimmed": steps,
            "max_chars": max_chars,
        }
    return current, steps


def _summarize_creature_sightings(sightings: list[dict], *, limit: int = 16) -> list[dict]:
    """Group observed creatures by type so nearby crowds do not hide less common mobs."""
    grouped: dict[tuple, dict] = {}
    for sighting in sightings:
        if not isinstance(sighting, dict):
            continue
        if sighting.get("type") not in (None, "creature"):
            continue
        key = (sighting.get("entry"), sighting.get("npc_flags"))
        record = grouped.get(key)
        if record is None:
            record = {
                field: sighting.get(field)
                for field in (
                    "name",
                    "entry",
                    "type",
                    "is_vendor",
                    "can_repair",
                    "npc_flags",
                    "faction_template",
                    "level",
                    "yards",
                    "bearing",
                    "position",
                )
                if sighting.get(field) is not None
            }
            record["count"] = 0
            grouped[key] = record
        else:
            if not record.get("name") and sighting.get("name"):
                record["name"] = sighting["name"]
            if isinstance(sighting.get("yards"), (int, float)) and (
                not isinstance(record.get("yards"), (int, float))
                or sighting["yards"] < record["yards"]
            ):
                for field in ("yards", "bearing", "position"):
                    if sighting.get(field) is not None:
                        record[field] = sighting[field]
        record["count"] += 1
    ordered = sorted(
        grouped.values(),
        key=lambda item: (
            float(item["yards"])
            if isinstance(item.get("yards"), (int, float))
            else float("inf")
        ),
    )
    return ordered[: max(0, int(limit))]


_QUEST_MATCH_STOPWORDS = frozenset(
    [
        "about",
        "after",
        "again",
        "alive",
        "also",
        "among",
        "another",
        "around",
        "back",
        "been",
        "before",
        "being",
        "between",
        "both",
        "bring",
        "carry",
        "could",
        "does",
        "down",
        "each",
        "even",
        "ever",
        "every",
        "first",
        "from",
        "give",
        "goes",
        "going",
        "have",
        "here",
        "into",
        "just",
        "keep",
        "know",
        "last",
        "less",
        "like",
        "long",
        "look",
        "made",
        "make",
        "many",
        "more",
        "most",
        "much",
        "must",
        "near",
        "need",
        "only",
        "other",
        "over",
        "same",
        "seen",
        "send",
        "should",
        "since",
        "some",
        "such",
        "take",
        "tell",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "told",
        "under",
        "until",
        "used",
        "very",
        "want",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "would",
        "your",
        "adult",
        "big",
        "elder",
        "large",
        "little",
        "old",
        "small",
        "wild",
        "young",
    ]
)


def _match_word_root(word: str) -> str:
    value = word.casefold()
    if len(value) > 4 and value.endswith("ies"):
        return value[:-3] + "y"
    if len(value) > 4 and value.endswith("ves"):
        return value[:-3] + "f"
    if len(value) > 4 and value.endswith("es"):
        return value[:-2]
    if len(value) > 3 and value.endswith("s"):
        return value[:-1]
    return value


def _quest_observed_creature_matches(
    quest: dict,
    details: str,
    sightings: list[dict],
    *,
    limit: int = 2,
) -> list[dict]:
    """Find previously observed creatures whose names share words with quest text.

    This is a language/observation comparison only: it does not supply any hidden
    creature, item or location data. The output is place/source evidence for the
    model to verify with live g.nearby(), not a command to attack a particular mob.
    """
    if (
        not isinstance(quest, dict)
        or quest.get("complete")
        or not quest.get("item_targets")
        or _quest_npc_is_current_goal(quest)
    ):
        return []
    text = " ".join(
        str(part or "")
        for part in (
            quest.get("objective_text"),
            " ".join(quest.get("objective_lines") or []),
            details,
        )
    ).casefold()
    query: list[tuple[str, str]] = []
    for token in re.findall(r"[a-z]+", text):
        if len(token) < 4 or token in _QUEST_MATCH_STOPWORDS:
            continue
        root = _match_word_root(token)
        if len(root) < 4 or root in _QUEST_MATCH_STOPWORDS:
            continue
        query.append((root, token))
    if not query:
        return []
    occurrences = Counter(root for root, _ in query)
    objective_text = " ".join(
        str(part or "")
        for part in (quest.get("objective_text"), " ".join(quest.get("objective_lines") or []))
    ).casefold()
    excluded_names = {
        str(name).strip().casefold()
        for name in (quest.get("speak_with") or [])
        if str(name).strip()
    }

    ranked: list[tuple[float, float, str, dict]] = []
    for sighting in sightings or []:
        if not isinstance(sighting, dict) or sighting.get("type") == "gameobject":
            continue
        name = str(sighting.get("name") or "").strip()
        if name.casefold() in excluded_names:
            continue
        name_tokens = [
            token
            for token in re.findall(r"[a-z]+", name.casefold())
            if len(token) >= 4 and token not in _QUEST_MATCH_STOPWORDS
        ]
        if not name_tokens:
            continue
        roots = {_match_word_root(token): token for token in name_tokens}
        matched_roots = [root for root in roots if root in occurrences]
        if not matched_roots:
            continue
        coverage = len(matched_roots) / len(name_tokens)
        score = coverage * sum(occurrences[root] for root in matched_roots)
        full_phrase = len(matched_roots) == len(name_tokens)
        if full_phrase:
            score += 2.0
        matched_words = list(
            dict.fromkeys(
                token for root, token in query if root in set(matched_roots)
            )
        )[:4]
        meters = sighting.get("yards")
        distance = float(meters) if isinstance(meters, (int, float)) else math.inf
        item = {
            key: sighting.get(key)
            for key in (
                "name",
                "entry",
                "level",
                "yards",
                "bearing",
                "position",
                "count",
            )
            if sighting.get(key) is not None
        }
        item["matched_quest_terms"] = matched_words
        item["direct_target_match"] = bool(name and name.casefold() in objective_text)
        ranked.append((-score, distance, name, item))

    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item for _, _, _, item in ranked[: max(0, int(limit))]]


def _format_observed_creature_matches(matches: list[dict], *, limit: int = 3) -> str:
    parts = []
    for match in list(matches or [])[: max(0, int(limit))]:
        if not isinstance(match, dict) or not match.get("name"):
            continue
        detail = str(match["name"])
        extras = []
        if isinstance(match.get("level"), (int, float)):
            extras.append(f"level {int(match['level'])}")
        if isinstance(match.get("yards"), (int, float)):
            bearing = str(match.get("bearing") or "").strip()
            extras.append(f"{float(match['yards']):g} yd{(' ' + bearing) if bearing else ''}")
        if extras:
            detail += " (" + ", ".join(extras) + ")"
        parts.append(detail)
    return ", ".join(parts)


_HEADING_EXPLORATION_PATTERN = re.compile(
    r"\b(?:explor(?:e|ed|ing|ation)|scout(?:ed|ing)?|search(?:ed|ing)?|"
    r"mov(?:e|ed|ing)|travel(?:ed|ing|led|ling)?)\b[^.\n]{0,80}\b(?:"
    r"(?:in\s+)?(?:a\s+)?new\s+direction|"
    r"(?:a\s+)?different\s+(?:heading|direction)|"
    r"north(?:east|west)?(?:ward)?|south(?:east|west)?(?:ward)?|"
    r"east(?:ward)?|west(?:ward)?)\b",
    re.IGNORECASE,
)


def _is_heading_exploration_text(value: object) -> bool:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    )
    return bool(_HEADING_EXPLORATION_PATTERN.search(text))


def summarize_situation(
    client_state: dict,
    active_quests: list[dict],
    quest_details: dict,
    map_view: dict,
    episodes: list[dict],
    all_creature_sightings: list[dict] | None = None,
) -> dict:
    """Summarize observed goal/map evidence without prescribing a route or target."""
    nearby = client_state.get("nearby") or []
    zone = map_view.get("zone_map") or {}
    world = map_view.get("world_map") or {}
    zone_sightings = list(zone.get("quest_sightings") or [])
    for quest_id, sightings in (
        (client_state.get("spatial") or {}).get("quest_sightings") or {}
    ).items():
        for sighting in sightings or []:
            if isinstance(sighting, dict):
                zone_sightings.append({**sighting, "quest_id": quest_id})
    recent_creature_sightings = [
        {
            key: sighting.get(key)
            for key in (
                "name",
                "entry",
                "type",
                "is_vendor",
                "can_repair",
                "npc_flags",
                "faction_template",
                "yards",
                "bearing",
                "position",
                "count",
            )
            if key in sighting
        }
        for sighting in (
            (client_state.get("spatial") or {}).get("recent_creature_sightings") or []
        )[:12]
        if isinstance(sighting, dict)
    ]
    creature_match_pool = all_creature_sightings or recent_creature_sightings
    known_vendors = [
        {
            key: sighting.get(key)
            for key in ("name", "entry", "yards", "bearing", "position")
            if sighting.get(key) is not None
        }
        for sighting in creature_match_pool
        if isinstance(sighting, dict) and sighting.get("is_vendor") is True
    ][:6]
    known_repairers = [
        {
            key: sighting.get(key)
            for key in ("name", "entry", "yards", "bearing", "position")
            if sighting.get(key) is not None
        }
        for sighting in creature_match_pool
        if isinstance(sighting, dict) and sighting.get("can_repair") is True
    ][:6]
    active_quest_ids = {
        int(quest["quest_id"])
        for quest in active_quests
        if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
    }
    quest_summaries = []
    for quest in active_quests[:10]:
        quest_id = str(quest.get("quest_id"))
        details = (
            quest_details.get(quest_id)
            or (client_state.get("quests") or {}).get(quest.get("quest_id"))
            or (client_state.get("quests") or {}).get(quest_id)
            or {}
        )
        target_entries = {
            target.get("creature_id")
            for target in quest.get("kill_targets") or []
            if isinstance(target, dict) and target.get("creature_id") is not None
        }
        target_names = (
            set(quest.get("speak_with") or [])
            if _quest_npc_is_current_goal(quest)
            else set()
        )
        matching = []
        for unit in nearby:
            if unit.get("entry") in target_entries or unit.get("name") in target_names:
                matching.append(
                    {
                        key: unit.get(key)
                        for key in ("name", "entry", "type", "distance", "position", "quest_marker")
                        if key in unit
                    }
                )
        sightings = [
            {
                key: sighting.get(key)
                for key in ("name", "entry", "yards", "bearing", "position", "percent")
                if key in sighting
            }
            for sighting in zone_sightings
            if str(sighting.get("quest_id")) == quest_id
        ]
        quest_summaries.append(
            {
                "quest_id": quest.get("quest_id"),
                "title": quest.get("title", ""),
                "complete": bool(quest.get("complete")),
                "objective_text": quest.get("objective_text", ""),
                "objective_lines": quest.get("objective_lines") or [],
                "direction_hints": quest.get("direction_hints") or [],
                "counts": quest.get("counts") or [],
                "directions": _clip_text(
                    details.get("details") or quest.get("directions") or "", 800
                ),
                "speak_with": quest.get("speak_with") or [],
                "speak_with_role": quest.get("speak_with_role") or "",
                "kill_targets": quest.get("kill_targets") or [],
                "item_targets": quest.get("item_targets") or [],
                "objective_progress": quest.get("objective_progress") or [],
                "visible_matches": matching[:6],
                "prior_sightings": sightings[:4],
                "observed_creature_matches": _quest_observed_creature_matches(
                    quest,
                    str(details.get("details") or ""),
                    creature_match_pool,
                ),
            }
        )

    recent_outcomes = []
    raw_outcomes = []
    for episode in episodes[-6:]:
        report = episode.get("report") if isinstance(episode.get("report"), dict) else {}
        progress = report.get("progress") if isinstance(report.get("progress"), dict) else {}
        result = report.get("result")
        result_text = (
            json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            if result is not None
            else ""
        )
        recent_outcomes.append(
            {
                "turn": episode.get("turn"),
                "progress_changed": progress.get("changed"),
                "progress_changes": progress.get("changes") or [],
                "moved_yards": progress.get("moved_yards", 0),
                "result": _clip_text(result_text, 200),
            }
        )
        raw_outcomes.append((episode, report, progress, result))

    last = recent_outcomes[-1] if recent_outcomes else {}
    last_episode = raw_outcomes[-1][0] if raw_outcomes else {}
    last_report = raw_outcomes[-1][1] if raw_outcomes else {}
    last_progress = raw_outcomes[-1][2] if raw_outcomes else {}
    last_result_value = raw_outcomes[-1][3] if raw_outcomes else {}
    last_result = dict(last_result_value) if isinstance(last_result_value, dict) else {}
    if isinstance(last_result_value, str):
        try:
            decoded = json.loads(last_result_value)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, dict):
            last_result = decoded
    result_code = str(last_result.get("result") or "").lower()
    last_code = " ".join(
        value for value in (result_code, str(last_result.get("reason") or "").lower()) if value
    ) or str(last.get("result") or "").lower()
    recent_moved = any(
        "position" in (outcome.get("progress_changes") or [])
        or float(outcome.get("moved_yards") or 0) >= 2
        for outcome in recent_outcomes[-4:]
    )
    visible_givers = [
        {
            key: giver.get(key)
            for key in ("name", "distance", "quest_marker", "quest_status", "position")
            if key in giver
        }
        for giver in (client_state.get("visible_quest_givers") or [])[:8]
    ]
    available_givers = [
        giver.get("name", "")
        for giver in visible_givers
        if giver.get("quest_marker") == "yellow_exclamation"
    ]
    visible_vendors = [
        {
            key: vendor.get(key)
            for key in ("guid", "entry", "name", "distance", "position")
            if vendor.get(key) is not None
        }
        for vendor in (client_state.get("visible_vendors") or [])[:8]
        if isinstance(vendor, dict)
    ]
    visible_repairers = [
        {
            key: repairer.get(key)
            for key in ("guid", "entry", "name", "distance", "position")
            if repairer.get(key) is not None
        }
        for repairer in (client_state.get("visible_repairers") or [])[:8]
        if isinstance(repairer, dict)
    ]
    broken_equipment = [
        {
            key: item.get(key)
            for key in (
                "slot",
                "guid",
                "entry",
                "name",
                "category",
                "subtype",
                "durability",
                "max_durability",
            )
            if item.get(key) is not None
        }
        for item in (
            (client_state.get("inventory_details") or {}).get("equipment") or []
        )[:19]
        if isinstance(item, dict) and item.get("broken") is True
    ][:8]
    current_offer_ids = [
        int(quest_id)
        for quest_id in (client_state.get("current_quest_offers") or [])
        if isinstance(quest_id, int)
    ]
    observed_offer_ids = list(
        dict.fromkeys(
            _quest_offer_ids(last_result)
            + _quest_offer_ids(client_state.get("dialog"))
            + current_offer_ids
        )
    )
    offered_accepted_ids = [
        quest_id for quest_id in observed_offer_ids if quest_id in active_quest_ids
    ]
    offered_new_ids = [
        quest_id for quest_id in observed_offer_ids if quest_id not in active_quest_ids
    ]
    last_result_kind = str(
        last_result.get("kind") or last_result.get("dialog_kind") or ""
    ).lower()
    progress_changes = list(last_progress.get("changes") or [])
    failed_actions = [
        {
            "action": _clip_text(failure.get("action", ""), 64),
            "reason": _clip_text(failure.get("reason", ""), 160),
        }
        for failure in list(last_report.get("failed_actions") or [])[-2:]
        if isinstance(failure, dict)
    ]
    last_attempt = {
        "turn": last_episode.get("turn"),
        "result_code": result_code or None,
        "result_kind": last_result_kind or None,
        "offered_quest_ids": observed_offer_ids,
        "offered_already_accepted_quest_ids": offered_accepted_ids,
        "offered_new_quest_ids": offered_new_ids,
        "progress_changed": last_progress.get("changed"),
        "quest_progress_changed": bool(
            set(progress_changes) & {"quest_log", "xp", "inventory"}
        ),
        "progress_changes": progress_changes,
        "moved_yards": float(last_progress.get("moved_yards") or 0.0),
        "failed_actions": failed_actions,
    }
    if any(quest["complete"] for quest in quest_summaries):
        blocker = "quest_ready_to_turn_in"
    elif (
        last_result_kind in ("quest_details", "quest_list", "gossip")
        and offered_accepted_ids
        and not offered_new_ids
    ):
        blocker = "dialogue_only_offered_already_accepted_quests"
    elif offered_new_ids and last_progress.get("changed") is False:
        blocker = "dialogue_offer_not_handled"
    elif "still_alive" in last_code or "no_lootable_corpse" in last_code:
        blocker = "combat_not_resolved_before_policy_return"
    elif "quest_not_found" in last_code or "no_quest_found" in last_code:
        blocker = "dialogue_offer_not_handled"
    elif any(
        marker in last_code
        for marker in ("target_not_observed", "no_target", "not_visible", "no_search_destination")
    ):
        blocker = (
            "target_unseen_after_search"
            if recent_moved
            else "target_unseen_and_no_search_movement"
        )
    elif quest_summaries and last.get("progress_changed") is False:
        blocker = "no_observed_progress_with_active_quest"
    elif not quest_summaries and available_givers:
        blocker = "available_quest_giver_visible"
    elif not quest_summaries:
        blocker = "no_active_quest_or_visible_giver"
    else:
        blocker = "unclear_review_evidence"

    zone_edges = None
    bounds = zone.get("bounds")
    world_position = (zone.get("position") or {}).get("world")
    if isinstance(bounds, dict) and isinstance(world_position, dict):
        zone_edges = {
            "north_yards": round(float(bounds["top"]) - float(world_position["x"]), 1),
            "south_yards": round(float(world_position["x"]) - float(bounds["bottom"]), 1),
            "west_yards": round(float(bounds["left"]) - float(world_position["y"]), 1),
            "east_yards": round(float(world_position["y"]) - float(bounds["right"]), 1),
        }

    recent_route = [
        {
            key: waypoint.get(key)
            for key in ("yards", "bearing", "position")
            if key in waypoint
        }
        for waypoint in ((map_view.get("minimap") or {}).get("recent_waypoints") or [])[-6:]
        if isinstance(waypoint, dict)
    ]

    return {
        "health": {
            "current": (client_state.get("me") or {}).get("health"),
            "max": (client_state.get("me") or {}).get("max_health"),
        },
        "attackers": [
            {
                key: attacker.get(key)
                for key in ("guid", "name", "entry", "distance", "health", "max_health")
                if key in attacker
            }
            for attacker in ((client_state.get("me") or {}).get("attackers") or [])[:4]
            if isinstance(attacker, dict)
        ],
        "recent_attackers": [
            {
                key: attacker.get(key)
                for key in (
                    "guid",
                    "name",
                    "entry",
                    "attacks",
                    "last_seen_seconds_ago",
                    "last_damage",
                    "last_kind",
                )
                if key in attacker
            }
            for attacker in (client_state.get("recent_attackers") or [])[:5]
            if isinstance(attacker, dict)
        ],
        "location": {
            "map": map_view.get("map"),
            "zone": zone.get("name"),
            "subzone": zone.get("subzone"),
            "zone_percent": (zone.get("position") or {}).get("percent"),
            "world_continent": world.get("continent"),
            "world_percent": (world.get("position") or {}).get("percent"),
            "zone_frame_edges_yards": zone_edges,
        },
        "discovered_areas": map_view.get("discovered_areas") or [],
        "recent_route_points": len(zone.get("visited_points") or []),
        "recent_route_waypoints": recent_route,
        "recent_position_movement": recent_moved,
        "active_quest_count": len(quest_summaries),
        "active_quests": quest_summaries,
        "recent_creature_sightings": recent_creature_sightings,
        "known_vendors": known_vendors,
        "known_repairers": known_repairers,
        "visible_quest_givers": visible_givers,
        "visible_vendors": visible_vendors,
        "visible_repairers": visible_repairers,
        "broken_equipment": broken_equipment,
        "available_quest_givers": available_givers,
        "current_quest_offers": client_state.get("current_quest_offers") or [],
        "recent_outcomes": recent_outcomes,
        "last_attempt": last_attempt,
        "likely_blocker": blocker,
    }


def summarize_episode_history(episodes: list[dict]) -> dict:
    """Deterministic long-horizon statistics for periodic reflection."""
    progress_changes = Counter()
    failures: dict[tuple[str, str], dict] = {}
    fingerprints = Counter()
    with_progress = 0
    without_progress = 0
    unknown_progress = 0
    for episode in episodes:
        changed = _episode_progress_changed(episode)
        if changed is True:
            with_progress += 1
        elif changed is False:
            without_progress += 1
        else:
            unknown_progress += 1
        report = episode.get("report") if isinstance(episode.get("report"), dict) else {}
        progress = report.get("progress") if isinstance(report.get("progress"), dict) else {}
        for change in progress.get("changes") or []:
            if isinstance(change, str):
                progress_changes[change] += 1
        for failure in report.get("failed_actions") or []:
            if not isinstance(failure, dict):
                continue
            action = _clip_text(failure.get("action", ""), 64)
            reason = _clip_text(failure.get("reason", ""), 160)
            key = (action, reason)
            entry = failures.setdefault(
                key, {"action": action, "reason": reason, "count": 0}
            )
            entry["count"] += 1
        fingerprint = str(episode.get("policy_fingerprint") or "")
        if fingerprint:
            fingerprints[fingerprint[:12]] += 1

    repeated = [
        {"fingerprint": fingerprint, "count": count}
        for fingerprint, count in fingerprints.most_common()
        if count > 1
    ][:5]
    return {
        "episode_count": len(episodes),
        "first_turn": episodes[0].get("turn") if episodes else None,
        "last_turn": episodes[-1].get("turn") if episodes else None,
        "episodes_with_progress": with_progress,
        "episodes_without_progress": without_progress,
        "episodes_without_progress_data": unknown_progress,
        "progress_change_counts": dict(progress_changes.most_common()),
        "top_failure_reasons": sorted(
            failures.values(), key=lambda item: (-item["count"], item["action"])
        )[:8],
        "repeated_policies": repeated,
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
        counts = [
            int(count)
            for count in (status.get("counts") or [])[:4]
            if isinstance(count, (int, float))
        ]
        objective_lines = [
            _clip_text(line, 160)
            for line in (target.get("objective_lines") or info.get("objective_texts") or [])[:4]
            if str(line).strip()
        ]
        active.append(
            {
                "quest_id": quest_id,
                "title": _clip_text(info.get("title", ""), 160),
                "objective_text": _clip_text(
                    target.get("objective_text") or info.get("objective_text") or "", 300
                ),
                "objective_lines": objective_lines,
                "direction_hints": info.get("direction_hints") or [],
                "counts": counts,
                "complete": bool(status.get("complete")),
                "speak_with": target.get("speak_with", [])[:5],
                "speak_with_role": (
                    target.get("speak_with_role") or info.get("speak_with_role") or ""
                ),
                "kill_targets": target.get("kill_targets", [])[:4],
                "item_targets": target.get("item_targets", [])[:4],
                "objective_progress": info.get("objective_progress") or [],
            }
        )
    return sorted(active, key=lambda quest: not quest["complete"])


def required_goal_level(goal: str) -> int | None:
    """Read an explicit level target stated by the operator's goal."""
    match = re.search(r"\blevel\s+(\d+)\b", goal, flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


class _AttentionWatcher:
    def __init__(
        self,
        client: HeadlessClient,
        limits: AgentLimits,
        *,
        attack_wake_allowed: Callable[[], bool],
        low_health_wake_allowed: bool = True,
        unexpected_attack_wake: bool = False,
    ) -> None:
        self.client = client
        self.limits = limits
        self._attack_wake_allowed = attack_wake_allowed
        self._low_health_wake_allowed = low_health_wake_allowed
        self._unexpected_attack_wake = unexpected_attack_wake
        self._own_alive = not client.dead
        self._event = asyncio.Event()
        self.reason = ""
        self.unexpected_attack = False
        self.attack_event: dict | None = None
        self._last_movement_at = -math.inf
        self._unsubscribe = client.journal.subscribe(self._observe)
        if client.closed.is_set():
            self._wake("connection closed")

    def _wake(self, reason: str) -> None:
        if not self._event.is_set():
            self.reason = reason
            self._event.set()

    def _observe(self, event: dict) -> None:
        kind = event["kind"]
        if kind in (
            "move_started",
            "move_sample",
            "move_finished",
            "move_interrupted",
            "move_cancelled",
            "teleported",
        ):
            self._last_movement_at = time.monotonic()
        if kind == "resurrected":
            self._own_alive = True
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
            self._unexpected_attack_wake
            and not self.client.dead
            and kind in ("attack_started", "melee", "spell_damage")
            and event.get("target") == own
            and event.get("attacker") != own
        ):
            self.unexpected_attack = True
            self.attack_event = {
                "kind": kind,
                "attacker": event.get("attacker"),
                "damage": event.get("damage"),
                "spell": event.get("spell"),
                "health": event.get("health"),
            }
            self._wake("this character was attacked")
            return
        if (
            self.limits.wake_on_attack
            and self._attack_wake_allowed()
            and self.client.attacking is None
            and not self.client._moving.locked()
            and time.monotonic() - getattr(self.client, "_last_combat_action_at", -math.inf)
            > 5.0
            and time.monotonic() - self._last_movement_at > 2.0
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
        elif kind == "unit_changed" and event.get("guid") == own:
            health, maximum = event.get("health"), event.get("max_health")
            if isinstance(health, (int, float)) and health > 0:
                self._own_alive = True
            if health == 0:
                if self._own_alive:
                    self._own_alive = False
                    self._wake("this character died")
            elif (
                self._low_health_wake_allowed
                and self.limits.wake_on_low_health
                and maximum
                and health / maximum < self.limits.health_attention_ratio
                and self.client.attacking is None
                and not self.client._moving.locked()
                and time.monotonic() - getattr(self.client, "_last_combat_action_at", -math.inf)
                > 5.0
                and time.monotonic() - self._last_movement_at > 2.0
            ):
                self._wake("this character's health fell below the attention threshold")

    def wait(self) -> asyncio.Future:
        return asyncio.create_task(self._event.wait())

    def close(self) -> None:
        self._unsubscribe()


class _CharacterDiedDuringInference(Exception):
    """Internal signal that a slow inference call should yield to death recovery."""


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
        clock: Callable[[], float] = time.monotonic,
        long_term_phase: float | None = None,
    ) -> None:
        if not goal.strip():
            raise ValueError("an agent goal is required")
        self.client = client
        self._current_decision_brief: dict | None = None
        self.api = GameAPI(
            client,
            last_quest_giver=lambda: memory.last_quest_giver,
            work_plan=lambda: memory.work_plan,
            decision_brief=lambda: self._current_decision_brief,
            movement_guard=self._movement_goal_guard,
        )
        self.backend = backend
        self.memory = memory
        self.goal = goal
        self.limits = limits or AgentLimits()
        self._clock = clock
        interval = self.limits.long_term_reasoning_interval
        if interval is None or interval <= 0:
            self._next_long_term_reasoning_at = math.inf
        else:
            if long_term_phase is None:
                identity = str(
                    getattr(client, "account", "") or getattr(client, "guid", "") or "agent"
                )
                seed = hashlib.sha256(identity.encode("utf-8")).digest()[0] / 255.0
            else:
                seed = max(0.0, min(1.0, float(long_term_phase)))
            self._next_long_term_reasoning_at = clock() + interval * (0.1 + 0.8 * seed)
        self.memory.ensure_goal(goal)
        episodes = self.memory.recent_episodes(1)
        self.last_report: dict | None = episodes[-1]["report"] if episodes else None
        self._last_policy_source: str | None = None
        self._pending_replan: str | None = None
        self._attack_wake_ready_at = 0.0
        self._visibility_refresh_ready_at = 0.0
        self._known_quests: dict[int, dict] = {}
        self._current_creature_sighting_groups: list[dict] = []
        self._known_creature_names: dict[int, str] = {}
        self._active_quest_ids_seen: set[int] = set()
        self._death_journal_seed: list[dict] = []
        self._active_death_hazards: list[dict] = []
        self._load_known_quest_history()
        self._set_activity("starting")

    def _load_known_quest_history(self) -> None:
        """Recover client-observed quest text and creature names after a restart."""
        path = getattr(self.client.journal, "path", None)
        if path is None or not path.exists():
            return
        try:
            events = Journal.load(path)
        except (OSError, ValueError):
            return
        death_cutoff = time.time() - max(1.0, self.limits.death_loop_window_seconds)
        death_seed = []
        for event in events:
            if not isinstance(event, dict):
                continue
            kind = event.get("kind")
            if kind == "appeared" and event.get("type") == "creature":
                try:
                    entry = int(event.get("entry"))
                except (TypeError, ValueError):
                    continue
                name = event.get("name")
                if isinstance(name, str) and name:
                    self._known_creature_names[entry] = name
            elif kind == "quest_info":
                try:
                    quest_id = int(event.get("quest_id"))
                except (TypeError, ValueError):
                    continue
                self._known_quests[quest_id] = _quest_knowledge_entry(quest_id, event)
            elif kind in ("quest_accepted", "quest_rewarded"):
                try:
                    quest_id = int(event.get("quest_id"))
                except (TypeError, ValueError):
                    continue
                self._active_quest_ids_seen.add(quest_id)
            elif kind in (
                "spirit_released",
                "corpse_query",
                "resurrected",
                "character_died_during_inference",
                "corpse_reclaim_delay",
            ):
                try:
                    recorded_at = float(event.get("t") or 0.0)
                except (TypeError, ValueError):
                    continue
                if recorded_at >= death_cutoff:
                    death_seed.append(event)
        self._death_journal_seed = death_seed[-400:]

    def _death_journal_events_since(self, since: float) -> list[dict]:
        live = self.client.journal.query(
            (
                "spirit_released",
                "corpse_query",
                "resurrected",
                "character_died_during_inference",
                "corpse_reclaim_delay",
            ),
            since=since,
        )
        combined = [
            event
            for event in [*self._death_journal_seed, *live]
            if isinstance(event, dict)
            and float(event.get("t") or 0.0) >= since
        ]
        deduped = {}
        for event in combined:
            key = (
                event.get("t"),
                event.get("kind"),
                event.get("result"),
                event.get("map"),
                event.get("x"),
                event.get("y"),
                event.get("z"),
            )
            deduped[key] = event
        return sorted(deduped.values(), key=lambda event: float(event.get("t") or 0.0))

    def _recent_death_history(self) -> list[dict]:
        cutoff = time.time() - max(1.0, self.limits.death_loop_window_seconds)
        return _recent_death_observations(
            self._death_journal_events_since(cutoff),
            self.memory.recent_episodes(DEATH_LOOP_HISTORY_EPISODES),
        )

    def _recent_attacker_observations(
        self, *, window_seconds: float = 600.0, limit: int = 5
    ) -> list[dict]:
        """Summarize units this client actually observed attacking the character."""
        if self.client.guid is None:
            return []
        own = _guid_key(self.client.guid)
        now = time.time()
        events = self.client.journal.query(
            (
                "attack_started",
                "melee",
                "spell_damage",
                "unexpected_attack_interrupted",
            ),
            since=now - max(1.0, window_seconds),
        )
        by_attacker: dict[str, dict] = {}
        for event in events:
            if not isinstance(event, dict):
                continue
            kind = str(event.get("kind") or "")
            attacker = event.get("attacker")
            if not attacker:
                continue
            attacker_key = _guid_key(attacker)
            if attacker_key == own:
                continue
            target = event.get("target")
            if kind != "unexpected_attack_interrupted" and (
                target is None or _guid_key(target) != own
            ):
                continue
            try:
                recorded_at = float(event.get("t") or 0.0)
            except (TypeError, ValueError):
                recorded_at = 0.0
            name = event.get("attacker_name")
            entry = None
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                obj = self.client.objects.get(int(attacker_key, 16))
                if obj is not None:
                    if not isinstance(name, str) or not name:
                        name = obj.name
                    entry = obj.entry or None
            record = by_attacker.setdefault(
                attacker_key, {"guid": attacker_key, "attacks": 0}
            )
            record["attacks"] += 1
            if isinstance(name, str) and name:
                record["name"] = name
            if entry:
                record["entry"] = entry
            record["last_kind"] = kind
            record["last_t"] = max(float(record.get("last_t") or 0.0), recorded_at)
            damage = event.get("damage")
            if isinstance(damage, (int, float)) and damage > 0:
                record["last_damage"] = damage
        observations = []
        for record in by_attacker.values():
            item = {key: value for key, value in record.items() if key != "last_t"}
            last_seen = float(record.get("last_t") or 0.0)
            if last_seen:
                item["last_seen_seconds_ago"] = round(max(0.0, now - last_seen), 1)
            observations.append(item)
        observations.sort(
            key=lambda item: float(item.get("last_seen_seconds_ago", math.inf))
        )
        return observations[: max(0, limit)]

    async def _wait_for_own_death(self) -> None:
        if self.client.dead:
            return
        if self.client.guid is None:
            await asyncio.Future()
        own = _guid_key(self.client.guid)
        event = asyncio.Event()

        def observe(journal_event: dict) -> None:
            if journal_event.get("kind") != "unit_changed":
                return
            if _guid_key(journal_event.get("guid")) != own:
                return
            health = journal_event.get("health")
            if isinstance(health, (int, float)) and health <= 0:
                event.set()

        unsubscribe = self.client.journal.subscribe(observe)
        try:
            if self.client.dead:
                return
            await event.wait()
        finally:
            unsubscribe()

    async def _complete_with_death_watch(self, messages: list[dict]) -> ModelReply | None:
        """Return None when this character dies while a model call is in flight."""
        if self.client.guid is None:
            return await self.backend.complete(messages)
        completion = asyncio.create_task(self.backend.complete(messages))
        death = asyncio.create_task(self._wait_for_own_death())
        try:
            done, _pending = await asyncio.wait(
                {completion, death}, return_when=asyncio.FIRST_COMPLETED
            )
            if completion in done:
                return completion.result()
            completion.cancel()
            await asyncio.gather(completion, return_exceptions=True)
            return None
        finally:
            death.cancel()
            await asyncio.gather(death, return_exceptions=True)
            if not completion.done():
                completion.cancel()
                await asyncio.gather(completion, return_exceptions=True)

    def _movement_goal_guard(self, x: float, y: float, z: float) -> dict | None:
        if not self._active_death_hazards:
            return None
        current_map = self.client.map_id
        current = self.client.position
        if current_map is None or current is None:
            return None
        destination = (float(x), float(y), float(z))
        here = (current.x, current.y, current.z)
        for anchor in (self.memory.initial_position, self.memory.last_quest_giver):
            if not isinstance(anchor, dict) or anchor.get("map") != current_map:
                continue
            if not all(isinstance(anchor.get(axis), (int, float)) for axis in ("x", "y", "z")):
                continue
            if math.dist(
                destination,
                (float(anchor["x"]), float(anchor["y"]), float(anchor["z"])),
            ) <= 15.0:
                return None
        for hazard in self._active_death_hazards:
            if hazard.get("map") not in (None, current_map):
                continue
            position = hazard.get("position")
            if not isinstance(position, list) or len(position) < 3:
                continue
            try:
                death_point = tuple(float(value) for value in position[:3])
            except (TypeError, ValueError):
                continue
            hazard_radius = max(
                self.limits.death_hazard_radius_yards,
                float(hazard.get("radius_yards") or 0.0),
            )
            destination_distance = math.dist(destination, death_point)
            current_distance = math.dist(here, death_point)
            if (
                destination_distance <= hazard_radius
                and destination_distance < current_distance
            ):
                return {
                    "reason": "recent_death_zone",
                    "recent_death_position": [round(value, 1) for value in death_point],
                    "destination_distance_yards": round(destination_distance, 1),
                    "death_count": hazard.get("death_count"),
                    "message": (
                        "Destination is inside an area where this character recently died. "
                        "Choose a different route, safer target, or preparation instead of "
                        "re-entering the same danger area unchanged."
                    ),
                }
        return None

    def _capture_live_quest_knowledge(self, full_quests: dict | None = None) -> None:
        creature_names = getattr(self.client, "_creature_names", {}) or {}
        for entry, name in creature_names.items():
            try:
                entry_int = int(entry)
            except (TypeError, ValueError):
                continue
            if isinstance(name, str) and name:
                self._known_creature_names[entry_int] = name
        objects = getattr(getattr(self.client, "objects", None), "objects", {}) or {}
        for obj in objects.values():
            entry = getattr(obj, "entry", None)
            name = getattr(obj, "name", None)
            if getattr(obj, "kind", None) == "creature" and entry and name:
                try:
                    self._known_creature_names[int(entry)] = str(name)
                except (TypeError, ValueError):
                    continue
        quests = full_quests if isinstance(full_quests, dict) else getattr(self.api, "quests", {})
        for quest_id, info in (quests or {}).items():
            if not isinstance(info, dict):
                continue
            try:
                qid = int(quest_id)
            except (TypeError, ValueError):
                continue
            if not (info.get("title") or info.get("objective_text") or info.get("objectives")):
                continue
            entry = _quest_knowledge_entry(qid, info)
            merged = dict(self._known_quests.get(qid) or {})
            for key, value in entry.items():
                if value not in (None, "", []):
                    merged[key] = value
            self._known_quests[qid] = merged
        for raw_quest_id in (self.client.quest_log or {}):
            try:
                self._active_quest_ids_seen.add(int(raw_quest_id))
            except (TypeError, ValueError):
                continue

    def _quest_target_terms(
        self, active_quests: list[dict]
    ) -> tuple[list[dict], list[dict]]:
        """Return historical and currently active creature terms from client quest data."""
        self._capture_live_quest_knowledge()
        active_ids = {
            int(quest["quest_id"])
            for quest in active_quests
            if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
        }
        active_terms: dict[tuple, dict] = {}
        historical_terms: dict[tuple, dict] = {}
        historical_ids = self._active_quest_ids_seen - active_ids
        for quest_id, known in self._known_quests.items():
            if quest_id not in active_ids and quest_id not in historical_ids:
                continue
            for objective in known.get("objectives") or []:
                if not isinstance(objective, dict):
                    continue
                creature_id = int(objective.get("creature_id") or 0)
                if not creature_id:
                    continue
                name = (
                    self._known_creature_names.get(creature_id)
                    or objective.get("inferred_label")
                    or ""
                )
                if not name:
                    continue
                term = {"name": str(name), "quest_id": quest_id, "creature_id": creature_id}
                key = (term["name"].casefold(), quest_id, creature_id)
                (active_terms if quest_id in active_ids else historical_terms)[key] = term
        for quest in active_quests:
            if not isinstance(quest, dict):
                continue
            quest_id = quest.get("quest_id")
            for objective in quest.get("objective_progress") or []:
                if not isinstance(objective, dict):
                    continue
                creature_id = objective.get("creature_id")
                label = objective.get("label")
                if not creature_id or not label:
                    continue
                try:
                    creature_int = int(creature_id)
                except (TypeError, ValueError):
                    continue
                term = {"name": str(label), "quest_id": quest_id, "creature_id": creature_int}
                active_terms[(term["name"].casefold(), quest_id, creature_int)] = term
        return list(historical_terms.values()), list(active_terms.values())

    def _related_area_sightings(self, active_quests: list[dict]) -> dict[int, list[dict]]:
        """Surface client-observed prior quest targets near the same named landmark."""
        if not active_quests:
            return {}
        self._capture_live_quest_knowledge()
        active_ids = {
            int(quest["quest_id"])
            for quest in active_quests
            if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
        }
        historical_ids = self._active_quest_ids_seen - active_ids
        if not historical_ids:
            return {}
        result: dict[int, list[dict]] = {}
        for quest in active_quests:
            if not isinstance(quest, dict) or not isinstance(quest.get("quest_id"), int):
                continue
            quest_id = int(quest["quest_id"])
            known = self._known_quests.get(quest_id) or {}
            active_text = " ".join(
                [
                    str(quest.get("objective_text") or ""),
                    str(known.get("details") or ""),
                ]
            )
            active_landmarks = _named_landmarks(active_text)
            if not active_landmarks:
                continue
            anchors = []
            seen = set()
            for prior_id in sorted(historical_ids):
                prior = self._known_quests.get(prior_id) or {}
                prior_landmarks = _named_landmarks(str(prior.get("details") or ""))
                shared = sorted(active_landmarks & prior_landmarks)
                if not shared:
                    continue
                for objective in prior.get("objectives") or []:
                    if not isinstance(objective, dict):
                        continue
                    creature_id = int(objective.get("creature_id") or 0)
                    if not creature_id:
                        continue
                    for sighting in self.api.sightings(entry=creature_id, limit=2):
                        if not isinstance(sighting, dict):
                            continue
                        position = sighting.get("position") or {}
                        if not all(
                            isinstance(position.get(axis), (int, float))
                            for axis in ("x", "y", "z")
                        ):
                            continue
                        key = (
                            creature_id,
                            round(float(position["x"]), 1),
                            round(float(position["y"]), 1),
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        name = (
                            sighting.get("name")
                            or self._known_creature_names.get(creature_id)
                            or objective.get("inferred_label")
                            or ""
                        )
                        anchors.append(
                            {
                                "name": name,
                                "entry": creature_id,
                                "yards": sighting.get("yards"),
                                "bearing": sighting.get("bearing"),
                                "position": {
                                    axis: round(float(position[axis]), 1)
                                    for axis in ("x", "y", "z")
                                },
                                "prior_quest_id": prior_id,
                                "shared_landmarks": shared,
                            }
                        )
            if anchors:
                anchors.sort(key=lambda item: float(item.get("yards") or 9999))
                result[quest_id] = anchors[:4]
        return result

    @staticmethod
    def _target_reference_matches(
        text: str, completed_terms: list[dict], active_terms: list[dict]
    ) -> tuple[list[dict], list[dict]]:
        remaining = text if isinstance(text, str) else ""
        stale = []
        active_names = {
            str(term["name"]).casefold()
            for term in active_terms
            if isinstance(term, dict) and term.get("name")
        }
        ordered = sorted(
            (
                term
                for term in completed_terms
                if isinstance(term, dict)
                and term.get("name")
                and str(term["name"]).casefold() not in active_names
            ),
            key=lambda term: len(str(term["name"])),
            reverse=True,
        )
        for term in ordered:
            pattern = _target_phrase_pattern(term["name"])
            if pattern is None:
                continue
            if pattern.search(remaining) is None:
                continue
            if term not in stale:
                stale.append(term)
            remaining = pattern.sub(
                lambda match: " " * (match.end() - match.start()), remaining
            )
        active = []
        for term in active_terms:
            if not isinstance(term, dict) or not term.get("name"):
                continue
            pattern = _target_phrase_pattern(term["name"])
            if pattern is not None and pattern.search(remaining):
                active.append(term)
        return stale, active

    @classmethod
    def _stale_text_only(
        cls, text: str, completed_terms: list[dict], active_terms: list[dict]
    ) -> bool:
        stale, active = cls._target_reference_matches(text, completed_terms, active_terms)
        return bool(stale) and not active

    @classmethod
    def _filter_stale_event_summaries(
        cls,
        events: list[dict],
        completed_terms: list[dict],
        active_terms: list[dict],
    ) -> list[dict]:
        """Drop agent-internal events that would reintroduce a completed target name."""
        if not completed_terms:
            return events
        kept = []
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("kind") == "plan_reset_stale_quest_targets":
                continue
            text = json.dumps(event, ensure_ascii=False, default=str)
            if cls._stale_text_only(text, completed_terms, active_terms):
                continue
            kept.append(event)
        return kept

    @staticmethod
    def _wrong_turn_in_npc(
        active_quests: list[dict], report: dict | None
    ) -> tuple[str, list[str]]:
        """Find a recent reward attempt made to an NPC not named by an active quest."""
        if not isinstance(report, dict):
            return "", []
        expected = sorted(
            {
                str(name).strip()
                for quest in active_quests
                if isinstance(quest, dict) and quest.get("complete") is True
                for name in (quest.get("speak_with") or [])
                if str(name).strip()
            }
        )
        if not expected:
            return "", []
        for failure in reversed(list(report.get("failed_actions") or [])):
            if not isinstance(failure, dict):
                continue
            if failure.get("action") not in (
                "complete_quest",
                "request_reward",
                "choose_reward",
            ):
                continue
            if str(failure.get("reason") or "") not in ("timeout", "reward_rejected"):
                continue
            attempted = _failed_target_name(failure)
            if attempted and attempted not in expected:
                return attempted, expected
        return "", []

    @staticmethod
    def _text_mentions_npc(text: object, npc: str) -> bool:
        return bool(npc) and npc.casefold() in str(text or "").casefold()

    def _reconcile_stale_quest_guidance(
        self,
        active_quests: list[dict],
        completed_terms: list[dict],
        active_terms: list[dict],
        *,
        turn: int,
        memories: list[dict] | None = None,
        long_term_memories: list[dict] | None = None,
        skills: list[dict] | None = None,
        reflection_text: str = "",
    ) -> tuple[list[dict], list[dict], list[dict], dict]:
        """Remove contradictory completed-quest guidance from active context."""
        memories = list(memories or [])
        long_term_memories = list(long_term_memories or [])
        skills = list(skills or [])
        if not active_quests or not completed_terms:
            return memories, long_term_memories, skills, {}
        review: dict = {}
        active_quest_ids = [
            quest.get("quest_id")
            for quest in active_quests
            if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
        ]

        def stale_fields(value: object) -> list[dict]:
            found: list[dict] = []

            def visit(node: object) -> None:
                if isinstance(node, str):
                    stale, active = self._target_reference_matches(
                        node, completed_terms, active_terms
                    )
                    if stale and not active:
                        for term in stale:
                            if term not in found:
                                found.append(term)
                    return
                if isinstance(node, dict):
                    for item in node.values():
                        visit(item)
                    return
                if isinstance(node, (list, tuple)):
                    for item in node:
                        visit(item)

            visit(value)
            return found

        plan = self.memory.work_plan
        if isinstance(plan, dict) and plan.get("phase") in ("quest", "turn_in", "grind"):
            stale = stale_fields(plan)
            if stale:
                self.memory.clear_work_plan()
                review["work_plan_cleared"] = True
                self.client.journal.record(
                    "plan_reset_stale_quest_targets",
                    turn=turn,
                    source="work_plan",
                    stale_target_count=len(stale),
                    completed_quest_ids=sorted(
                        {
                            int(term["quest_id"])
                            for term in stale
                            if isinstance(term.get("quest_id"), int)
                        }
                    ),
                    active_quest_ids=active_quest_ids,
                )
        strategy = self.memory.strategy
        if isinstance(strategy, dict) and (strategy.get("intent") or strategy.get("plan")):
            stale = stale_fields(strategy)
            if stale:
                self.memory.clear_strategy()
                review["strategy_cleared"] = True
                self.client.journal.record(
                    "plan_reset_stale_quest_targets",
                    turn=turn,
                    source="strategy",
                    stale_target_count=len(stale),
                    completed_quest_ids=sorted(
                        {
                            int(term["quest_id"])
                            for term in stale
                            if isinstance(term.get("quest_id"), int)
                        }
                    ),
                    active_quest_ids=active_quest_ids,
                )

        def filter_memories(items: list[dict]) -> list[dict]:
            kept = []
            omitted = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                stale, active = self._target_reference_matches(
                    str(item.get("text") or ""), completed_terms, active_terms
                )
                if stale and not active:
                    omitted += 1
                    continue
                kept.append(item)
            if omitted:
                review["omitted_stale_memories"] = (
                    int(review.get("omitted_stale_memories") or 0) + omitted
                )
            return kept

        memories = filter_memories(memories)
        long_term_memories = filter_memories(long_term_memories)

        kept_skills = []
        stale_skill_names = []
        for skill in skills:
            if not isinstance(skill, dict):
                continue
            text = f"{skill.get('description') or ''} {skill.get('source') or ''}"
            stale, active = self._target_reference_matches(text, completed_terms, active_terms)
            if stale and not active:
                stale_skill_names.append(str(skill.get("name") or ""))
                continue
            kept_skills.append(skill)
        if stale_skill_names:
            review["stale_skills"] = stale_skill_names[:6]
        skills = kept_skills

        if reflection_text:
            stale, active = self._target_reference_matches(
                reflection_text, completed_terms, active_terms
            )
            if stale and not active:
                review["latest_reflection_references_completed_targets"] = True

        if not review:
            return memories, long_term_memories, skills, {}
        review["completed_quest_ids_omitted"] = sorted(
            {
                int(term["quest_id"])
                for term in completed_terms
                if isinstance(term.get("quest_id"), int)
            }
        )
        review["active_quests"] = [
            {
                "quest_id": quest.get("quest_id"),
                "title": quest.get("title", ""),
                "objective_text": quest.get("objective_text", ""),
                "objective_progress": quest.get("objective_progress") or [],
            }
            for quest in active_quests[:3]
            if isinstance(quest, dict)
        ]
        review["authority"] = (
            "Active quest text and objective_progress are the current target truth. "
            "Older completed-quest target names were removed from active guidance; do not "
            "reintroduce creature names from completed quests."
        )
        return memories, long_term_memories, skills, review

    def _reconcile_completed_npc_guidance(
        self, active_quests: list[dict], *, turn: int
    ) -> dict:
        """Drop plans that search for or travel to an NPC from a completed quest."""
        self._capture_live_quest_knowledge()
        active_ids = {
            int(quest["quest_id"])
            for quest in active_quests
            if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
        }
        if not active_ids:
            return {}
        active_npcs = {
            str(name).strip().casefold()
            for quest in active_quests
            if isinstance(quest, dict)
            for name in (quest.get("speak_with") or [])
            if str(name).strip()
        }
        active_text = " ".join(
            part
            for quest in active_quests
            if isinstance(quest, dict) and quest.get("complete") is not True
            for part in (
                str(quest.get("objective_text") or ""),
                *(
                    str(objective.get("label") or "")
                    for objective in (quest.get("objective_progress") or [])
                    if isinstance(objective, dict)
                ),
            )
            if part
        )
        historical_ids = self._active_quest_ids_seen - active_ids
        completed_npcs: list[str] = []
        for quest_id in sorted(historical_ids):
            known = self._known_quests.get(quest_id) or {}
            for raw_name in known.get("speak_with") or []:
                name = str(raw_name or "").strip()
                if not name or name.casefold() in active_npcs:
                    continue
                pattern = _target_phrase_pattern(name)
                if pattern is not None and pattern.search(active_text):
                    continue
                if name not in completed_npcs:
                    completed_npcs.append(name)
        if not completed_npcs:
            return {}

        def stale_npcs(value: object) -> list[str]:
            text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, default=str)
            )
            action = (
                r"(?:search(?:ing)?\s+for|find|locate|go\s+to|move\s+to|travel\s+to|"
                r"talk\s+to|speak\s+(?:to|with)|return\s+to|meet|approach|reach)"
            )
            found: list[str] = []
            for name in sorted(completed_npcs, key=len, reverse=True):
                phrase = _target_phrase_pattern(name)
                if phrase is None:
                    continue
                if re.search(
                    rf"\b{action}\s+(?:the\s+)?{phrase.pattern}",
                    text,
                    flags=re.IGNORECASE,
                ):
                    found.append(name)
            return found

        plan = self.memory.work_plan
        plan_npcs: list[str] = []
        if isinstance(plan, dict):
            steps = plan.get("steps") or []
            current_index = int(plan.get("current_step") or 0)
            current_step: dict = {}
            if 0 <= current_index < len(steps) and isinstance(steps[current_index], dict):
                current_step = steps[current_index]
            plan_npcs = stale_npcs(
                " ".join(
                    str(part or "")
                    for part in (
                        plan.get("objective"),
                        current_step.get("text"),
                        current_step.get("done_when"),
                    )
                )
            )
        strategy = self.memory.strategy
        strategy_npcs = (
            stale_npcs(strategy)
            if isinstance(strategy, dict)
            and (strategy.get("intent") or strategy.get("plan") or strategy.get("expectation"))
            else []
        )
        if not plan_npcs and not strategy_npcs:
            return {}

        omitted = list(dict.fromkeys([*plan_npcs, *strategy_npcs]))
        plan_npc = plan_npcs[0] if plan_npcs else ""
        strategy_npc = strategy_npcs[0] if strategy_npcs else ""
        work_plan_cleared = False
        strategy_cleared = False
        if plan_npc:
            self.memory.clear_work_plan()
            work_plan_cleared = True
            self.client.journal.record(
                "plan_reset_completed_npc_guidance",
                turn=turn,
                source="work_plan",
                npc=plan_npc,
                active_quest_ids=sorted(active_ids)[:3],
            )
        if (
            (strategy_npc or plan_npc)
            and isinstance(strategy, dict)
            and (strategy.get("intent") or strategy.get("plan") or strategy.get("expectation"))
        ):
            self.memory.clear_strategy()
            strategy_cleared = True
            self.client.journal.record(
                "plan_reset_completed_npc_guidance",
                turn=turn,
                source="strategy",
                npc=strategy_npc or plan_npc,
                active_quest_ids=sorted(active_ids)[:3],
            )
        return {
            "work_plan_cleared": work_plan_cleared,
            "strategy_cleared": strategy_cleared,
            "completed_npc_names_omitted": omitted,
            "authority": (
                "Completed-quest NPC guidance was removed from active planning. Use the "
                "live active quest objective text, objective_progress and observed NPCs "
                "instead of revisiting an old quest's NPC."
            ),
        }

    def _reconcile_wrong_turn_in_guidance(
        self, active_quests: list[dict]
    ) -> tuple[str, list[str], bool]:
        """Remove plan/strategy guidance that names a rejected turn-in NPC."""
        wrong_npc, expected_npcs = self._wrong_turn_in_npc(active_quests, self.last_report)
        if not wrong_npc:
            return "", [], False
        reset = False
        plan = self.memory.work_plan
        if isinstance(plan, dict) and self._text_mentions_npc(
            json.dumps(plan, ensure_ascii=False), wrong_npc
        ):
            self.memory.clear_work_plan()
            reset = True
            self.client.journal.record(
                "turn_in_guidance_reset",
                source="work_plan",
                reason="wrong_turn_in_npc",
                correct_turn_in_count=len(expected_npcs),
            )
        strategy = self.memory.strategy
        if isinstance(strategy, dict) and self._text_mentions_npc(
            json.dumps(strategy, ensure_ascii=False), wrong_npc
        ):
            self.memory.clear_strategy()
            reset = True
            self.client.journal.record(
                "turn_in_guidance_reset",
                source="strategy",
                reason="wrong_turn_in_npc",
                correct_turn_in_count=len(expected_npcs),
            )
        return wrong_npc, expected_npcs, reset

    @staticmethod
    def _is_generic_quest_search(value: object) -> bool:
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        ).casefold()
        return any(
            marker in text
            for marker in (
                "yellow_exclamation",
                "new quest giver",
                "find a quest giver",
                "find quest giver",
                "accept a new quest",
                "accept new quest",
            )
        )

    def _reconcile_active_quest_priority(self, active_quests: list[dict]) -> bool:
        """Drop a generic new-quest search plan once an active quest is in the log."""
        if not active_quests:
            return False
        if len(self._recent_death_history()) >= max(1, self.limits.death_loop_runs):
            return False
        reset = False
        active_ids = [
            quest.get("quest_id")
            for quest in active_quests[:3]
            if isinstance(quest, dict) and quest.get("quest_id") is not None
        ]
        plan = self.memory.work_plan
        if (
            isinstance(plan, dict)
            and isinstance(plan.get("objective"), str)
            and self._is_generic_quest_search(plan.get("objective"))
        ):
            self.memory.clear_work_plan()
            reset = True
            self.client.journal.record(
                "plan_reset_active_quest_priority",
                source="work_plan",
                active_quest_ids=active_ids,
            )
        strategy = self.memory.strategy
        if isinstance(strategy, dict) and self._is_generic_quest_search(strategy):
            self.memory.clear_strategy()
            reset = True
            self.client.journal.record(
                "plan_reset_active_quest_priority",
                source="strategy",
                active_quest_ids=active_ids,
            )
        return reset

    @staticmethod
    def _quest_ids_in_accept_text(value: object, active_ids: set[int]) -> list[int]:
        if not active_ids:
            return []
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        )
        found: list[int] = []
        for quest_id in sorted(active_ids):
            quest_text = str(quest_id)
            patterns = (
                rf"\baccept(?:ed|ing)?(?:_quest)?\b[^\n.;]{{0,90}}\b{quest_text}\b",
                rf"\b(?:quest|q)\s*#?{quest_text}\b[^\n.;]{{0,60}}\baccept",
            )
            for pattern in patterns:
                for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                    prefix = text[max(0, match.start() - 24) : match.start()].casefold()
                    if re.search(r"(?:do not|don't|dont|never|not)\s*$", prefix):
                        continue
                    if quest_id not in found:
                        found.append(quest_id)
        return found

    def _reconcile_accepted_quest_plan(self, active_quests: list[dict]) -> dict:
        """Retire stored accept-quest steps whose quest is already in the live log."""
        active_by_id = {
            int(quest["quest_id"]): quest
            for quest in active_quests
            if isinstance(quest, dict)
            and isinstance(quest.get("quest_id"), int)
        }
        if not active_by_id:
            return {}
        active_ids = set(active_by_id)
        plan = self.memory.work_plan
        steps = copy.deepcopy(plan.get("steps") or []) if isinstance(plan, dict) else []
        satisfied_steps: list[str] = []
        matched_ids: list[int] = []
        work_plan_cleared = False
        advanced_to: int | None = None

        if isinstance(plan, dict):
            for step in steps:
                if not isinstance(step, dict) or step.get("status") == "done":
                    continue
                ids = self._quest_ids_in_accept_text(step.get("text"), active_ids)
                if not ids:
                    continue
                step["status"] = "done"
                satisfied_steps.append(_clip_text(str(step.get("text") or ""), 200))
                for quest_id in ids:
                    if quest_id not in matched_ids:
                        matched_ids.append(quest_id)
            objective_ids = self._quest_ids_in_accept_text(plan.get("objective"), active_ids)
            for quest_id in objective_ids:
                if quest_id not in matched_ids:
                    matched_ids.append(quest_id)
            if satisfied_steps or objective_ids:
                next_step = next(
                    (
                        index
                        for index, step in enumerate(steps)
                        if isinstance(step, dict) and step.get("status") != "done"
                    ),
                    None,
                )
                if next_step is None:
                    self.memory.clear_work_plan()
                    work_plan_cleared = True
                else:
                    updated = {**plan, "steps": steps, "current_step": next_step}
                    if objective_ids:
                        observed = "; ".join(
                            f"{quest_id} {active_by_id[quest_id].get('title', '')}".strip()
                            for quest_id in matched_ids
                        )
                        updated["objective"] = f"Advance active quest(s): {observed}"
                    saved = self.memory.save_work_plan(updated)
                    self._journal_work_plan(saved, source="host", turn=self.memory.turn + 1)
                    advanced_to = next_step

        strategy = self.memory.strategy
        strategy_ids = (
            self._quest_ids_in_accept_text(strategy, active_ids)
            if isinstance(strategy, dict) and (strategy.get("intent") or strategy.get("plan"))
            else []
        )
        for quest_id in strategy_ids:
            if quest_id not in matched_ids:
                matched_ids.append(quest_id)
        strategy_cleared = False
        if (
            (strategy_ids or work_plan_cleared)
            and isinstance(strategy, dict)
            and (strategy.get("intent") or strategy.get("plan") or strategy.get("expectation"))
        ):
            self.memory.clear_strategy()
            strategy_cleared = True

        if not matched_ids:
            return {}

        matched_ids = sorted(set(matched_ids))
        step_text = satisfied_steps[0] if satisfied_steps else ""
        self.client.journal.record(
            "plan_step_satisfied",
            turn=self.memory.turn + 1,
            source="quest_log",
            step_text=step_text,
            completed_quest_ids=matched_ids,
            work_plan_cleared=work_plan_cleared,
            advanced_to_step=advanced_to,
            strategy_cleared=strategy_cleared,
        )
        return {
            "accepted_quest_plan_satisfied": True,
            "satisfied_work_step": step_text,
            "already_accepted_quest_ids": matched_ids,
            "work_plan_cleared": work_plan_cleared,
            "strategy_cleared": strategy_cleared,
            "authority": (
                f"Quest(s) {matched_ids} are already in g.quest_log. Any accept step for them "
                "is satisfied; do not call g.accept_quest again. Read the live quest text and "
                "objective_progress to pursue or turn in the next objective."
            ),
        }

    def _reconcile_recovery_plan(self, active_quests: list[dict]) -> bool:
        """Clear a stale recovery plan when a healthy agent has a safe active quest."""
        plan = self.memory.work_plan
        if not isinstance(plan, dict) or plan.get("phase") != "recovery":
            return False
        me = self.api.me
        if not isinstance(me, dict) or me.get("dead") or me.get("attackers"):
            return False
        health = me.get("health") or 0
        max_health = me.get("max_health") or 0
        if max_health > 0 and health < max_health * 0.6:
            return False
        death_hazards = _death_hazard_clusters(
            self._recent_death_history(),
            map_id=self.client.map_id,
            base_radius_yards=self.limits.death_hazard_radius_yards,
        )
        safe_quest_ids: list[object] = []
        for quest in active_quests:
            if not isinstance(quest, dict) or quest.get("complete") is True:
                continue
            for objective in quest.get("objective_progress") or []:
                if not isinstance(objective, dict) or objective.get("complete") is True:
                    continue
                creature_id = objective.get("creature_id")
                if not isinstance(creature_id, int) or not creature_id:
                    continue
                sightings = self.api.sightings(entry=creature_id, limit=2)
                if not sightings or any(
                    not _point_in_death_area(
                        sighting.get("position"),
                        death_hazards,
                        radius_yards=self.limits.death_hazard_radius_yards,
                    )
                    for sighting in sightings
                ):
                    safe_quest_ids.append(quest.get("quest_id"))
                    break
            if safe_quest_ids:
                break
        if safe_quest_ids:
            self.memory.clear_work_plan()
            self.memory.clear_strategy()
            self.client.journal.record(
                "recovery_plan_cleared_for_quest",
                active_quest_ids=safe_quest_ids,
            )
            return True
        position = self.client.position
        if position is None or _point_in_death_area(
            {"x": position.x, "y": position.y, "z": position.z},
            death_hazards,
            radius_yards=self.limits.death_hazard_radius_yards + 10.0,
        ):
            return False
        steps = copy.deepcopy(plan.get("steps") or [])
        current_index = int(plan.get("current_step") or 0)
        if (
            not 0 <= current_index < len(steps)
            or not isinstance(steps[current_index], dict)
            or not self._is_safe_location_step(steps[current_index])
        ):
            return False
        step_text = _clip_text(str(steps[current_index].get("text") or ""), 200)
        steps[current_index]["status"] = "done"
        next_step = next(
            (
                index
                for index, step in enumerate(steps)
                if isinstance(step, dict) and step.get("status") != "done"
            ),
            None,
        )
        self.memory.clear_strategy()
        if next_step is None:
            self.memory.clear_work_plan()
            self.client.journal.record(
                "recovery_step_satisfied",
                step_text=step_text,
                next_step=None,
                plan_cleared=True,
            )
            return True
        saved = self.memory.save_work_plan(
            {**plan, "steps": steps, "current_step": next_step}
        )
        self._journal_work_plan(saved, source="host", turn=self.memory.turn + 1)
        self.client.journal.record(
            "recovery_step_satisfied",
            step_text=step_text,
            next_step=next_step,
            plan_cleared=False,
        )
        return True

    @staticmethod
    def _is_safe_location_step(step: object) -> bool:
        if not isinstance(step, dict):
            return False
        text = f"{step.get('text') or ''} {step.get('done_when') or ''}".casefold()
        return any(
            marker in text
            for marker in (
                "safer location",
                "safe location",
                "safe area",
                "away from hostile",
                "away from the hostile",
                "move away from",
            )
        )

    @staticmethod
    def _is_inventory_cleanup_text(value: object) -> bool:
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        ).casefold()
        return any(
            marker in text
            for marker in (
                "free up inventory",
                "free up a bag slot",
                "free up bag slot",
                "free up a slot",
                "free inventory",
                "inventory space",
                "free a bag slot",
                "free bag slot",
                "free an inventory slot",
                "free_slots",
                "inventory_full",
                "make room in inventory",
                "destroying a low-value",
                "destroy a low-value",
                "destroy low-value",
                "empty a stack",
                "sell a whole stack",
            )
        )

    def _reconcile_satisfied_inventory_plan(self, client_state: dict) -> dict:
        """Retire an inventory-cleanup step once observed bag space exists."""
        details = client_state.get("inventory_details")
        if not isinstance(details, dict):
            details = self.api.inventory_details
        bags = details.get("bags") if isinstance(details, dict) else None
        if not isinstance(bags, dict):
            return {}
        try:
            total_slots = int(bags.get("total_slots") or 0)
            free_slots = int(bags.get("free_slots") or 0)
        except (TypeError, ValueError):
            return {}
        if total_slots <= 0 or free_slots <= 0:
            return {}

        plan = self.memory.work_plan
        steps = copy.deepcopy(plan.get("steps") or []) if isinstance(plan, dict) else []
        current_index = (
            int(plan.get("current_step") or 0) if isinstance(plan, dict) else -1
        )
        current_step: dict = {}
        if (
            isinstance(plan, dict)
            and 0 <= current_index < len(steps)
            and isinstance(steps[current_index], dict)
        ):
            current_step = steps[current_index]
        objective_matches = bool(
            isinstance(plan, dict)
            and self._is_inventory_cleanup_text(plan.get("objective"))
        )
        plan_matches = bool(
            isinstance(plan, dict)
            and (
                (
                    current_step
                    and (
                        self._is_inventory_cleanup_text(current_step.get("text"))
                        or self._is_inventory_cleanup_text(current_step.get("done_when"))
                    )
                )
                or objective_matches
            )
        )
        strategy = self.memory.strategy
        strategy_matches = isinstance(strategy, dict) and (
            self._is_inventory_cleanup_text(strategy)
        )
        if not plan_matches and not strategy_matches:
            return {}

        step_text = str(
            current_step.get("text")
            or (plan.get("objective") if isinstance(plan, dict) else "")
            or "free inventory space"
        )
        work_plan_cleared = False
        advanced_to: int | None = None
        if plan_matches:
            if objective_matches:
                self.memory.clear_work_plan()
                work_plan_cleared = True
            else:
                steps[current_index]["status"] = "done"
                next_step = next(
                    (
                        index
                        for index, step in enumerate(steps)
                        if isinstance(step, dict) and step.get("status") != "done"
                    ),
                    None,
                )
                if next_step is None:
                    self.memory.clear_work_plan()
                    work_plan_cleared = True
                else:
                    saved = self.memory.save_work_plan(
                        {**plan, "steps": steps, "current_step": next_step}
                    )
                    self._journal_work_plan(
                        saved, source="host", turn=self.memory.turn + 1
                    )
                    advanced_to = next_step

        strategy_cleared = False
        if strategy_matches:
            self.memory.clear_strategy()
            strategy_cleared = True

        self.client.journal.record(
            "plan_step_satisfied",
            turn=self.memory.turn + 1,
            source="inventory_space",
            step_text=_clip_text(step_text, 200),
            free_slots=free_slots,
            total_slots=total_slots,
            work_plan_cleared=work_plan_cleared,
            advanced_to_step=advanced_to,
            strategy_cleared=strategy_cleared,
        )
        return {
            "inventory_cleanup_satisfied": True,
            "satisfied_work_step": _clip_text(step_text, 200),
            "inventory_free_slots": free_slots,
            "inventory_total_slots": total_slots,
            "work_plan_cleared": work_plan_cleared,
            "strategy_cleared": strategy_cleared,
            "authority": (
                f"Bag space is already available ({free_slots} of {total_slots} slots free). "
                "The inventory-cleanup step is satisfied; do not destroy or sell more items "
                "solely to free space. Choose a new quest, travel, vendor or exploration step."
            ),
        }

    def _apply_observed_quest_match_override(
        self,
        situation: dict,
        *,
        stale_review: dict | None = None,
        recent_episodes: list[dict] | None = None,
        stuck: dict | None = None,
        reflection_context: dict | None = None,
        memories: list[dict] | None = None,
        long_term_memories: list[dict] | None = None,
        previous_attempt: dict | None = None,
        last_policy: dict | None = None,
    ) -> list[dict]:
        """Let client-observed quest-text matches supersede blind heading searches."""
        matches: list[dict] = []
        active_ids: list[object] = []
        for quest in situation.get("active_quests") or []:
            if not isinstance(quest, dict):
                continue
            quest_matches = [
                match
                for match in (quest.get("observed_creature_matches") or [])
                if isinstance(match, dict) and match.get("name")
            ]
            if not quest_matches:
                continue
            if quest.get("quest_id") is not None:
                active_ids.append(quest["quest_id"])
            for match in quest_matches:
                matches.append({"quest_id": quest.get("quest_id"), **match})
        if not matches:
            return []

        matched_names = list(
            dict.fromkeys(
                str(match["name"]) for match in matches if match.get("name")
            )
        )[:4]
        reset_sources: list[str] = []
        plan = self.memory.work_plan
        if isinstance(plan, dict):
            focus = _work_plan_focus(plan) or {}
            plan_text = " ".join(
                str(part or "")
                for part in (
                    plan.get("objective"),
                    focus.get("step_text"),
                    plan.get("fallback"),
                )
            )
            if _is_heading_exploration_text(plan_text):
                self.memory.clear_work_plan()
                reset_sources.append("work_plan")
        strategy = self.memory.strategy
        if isinstance(strategy, dict) and _is_heading_exploration_text(strategy):
            self.memory.clear_strategy()
            reset_sources.append("strategy")

        if reset_sources:
            if stale_review is not None:
                if "work_plan" in reset_sources:
                    stale_review["work_plan_cleared"] = True
                if "strategy" in reset_sources:
                    stale_review["strategy_cleared"] = True
                stale_review["observed_creature_matches_available"] = True
            self.client.journal.record(
                "observed_quest_match_plan_reset",
                sources=reset_sources,
                active_quest_ids=active_ids[:3],
                observed_matches=matched_names,
            )

        replacement = (
            "[prior heading search superseded by a client-observed quest creature match]"
        )
        for episode in recent_episodes or []:
            if not isinstance(episode, dict):
                continue
            if _is_heading_exploration_text(episode.get("intent")):
                episode["intent"] = replacement
                episode["superseded_by_observed_match"] = True
            if _is_heading_exploration_text(episode.get("policy")):
                episode["policy"] = replacement
                episode["policy_omitted"] = True
        if isinstance(stuck, dict) and _is_heading_exploration_text(stuck.get("last_intent")):
            stuck["last_intent"] = replacement
            stuck["superseded_by_observed_match"] = True
        if isinstance(last_policy, dict) and _is_heading_exploration_text(
            last_policy.get("intent")
        ):
            last_policy["intent"] = replacement
            last_policy.pop("source", None)
            last_policy.pop("source_truncated", None)
            last_policy["source_omitted"] = (
                "heading-only search superseded by a client-observed quest creature match"
            )

        for collection in (reflection_context, previous_attempt):
            if not isinstance(collection, dict):
                continue
            if any(
                _is_heading_exploration_text(collection.get(key))
                for key in ("summary", "diagnosis", "next_test")
            ):
                if collection is reflection_context:
                    collection["summary"] = replacement
                    collection["diagnosis"] = (
                        "Client observations now identify quest-text creature matches; "
                        "replace the blind heading search with that observed evidence."
                    )
                collection["next_test"] = (
                    f"Move toward the last client-observed location of {matched_names[0]} "
                    "using g.sightings(name=...) and verify live targets with g.nearby; "
                    "do not choose another random compass heading."
                )
                collection["superseded_by_observed_match"] = True

        for collection in (memories, long_term_memories):
            if collection is None:
                continue
            collection[:] = [
                item
                for item in collection
                if not (
                    isinstance(item, dict)
                    and _is_heading_exploration_text(item.get("text"))
                )
            ]
        return matches

    @staticmethod
    def _blocked_turn_in_names(active_quests: list[dict]) -> dict[str, str]:
        names: dict[str, str] = {}
        for quest in active_quests:
            if not isinstance(quest, dict) or quest.get("complete") is True:
                continue
            if str(quest.get("speak_with_role") or "").casefold() != "turn_in":
                continue
            for name in quest.get("speak_with") or []:
                if str(name).strip():
                    names[str(name).strip().casefold()] = str(name).strip()
        return names

    @staticmethod
    def _is_turn_in_npc_action(text: object, blocked_names: dict[str, str]) -> bool:
        lowered = str(text or "").strip().casefold()
        if not lowered or not any(name in lowered for name in blocked_names):
            return False
        return lowered.startswith(
            (
                "move to",
                "go to",
                "talk to",
                "speak with",
                "return to",
                "find ",
                "approach ",
                "visit ",
            )
        )

    @staticmethod
    def _mentions_missing_waypoint(value: object) -> bool:
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        ).casefold()
        return any(
            marker in text
            for marker in (
                "observed waypoint",
                "suggested_target_waypoint",
                "suggested search waypoint",
                "move to the waypoint",
                "prior sighting",
                "nearest prior",
                "previously observed location",
            )
        )

    def _reconcile_missing_waypoint_guidance(self, context: dict, brief: dict) -> bool:
        """Clear guidance that requires a target waypoint the current brief lacks."""
        if brief.get("suggested_target_waypoint") or brief.get("suggested_search_waypoint"):
            return False
        plan = self.memory.work_plan
        plan_stale = isinstance(plan, dict) and self._mentions_missing_waypoint(plan)
        strategy = self.memory.strategy
        strategy_stale = isinstance(strategy, dict) and self._mentions_missing_waypoint(
            strategy
        )
        if not plan_stale and not strategy_stale:
            return False
        if plan_stale:
            self.memory.clear_work_plan()
            self.client.journal.record(
                "plan_reset_missing_waypoint",
                source="work_plan",
                heading=brief.get("preferred_heading"),
            )
        if strategy_stale:
            self.memory.clear_strategy()
            self.client.journal.record(
                "plan_reset_missing_waypoint",
                source="strategy",
                heading=brief.get("preferred_heading"),
            )
        context["work_plan"] = self.memory.work_plan
        context["strategy"] = self.memory.strategy
        for episode in context.get("recent_episodes") or []:
            if isinstance(episode, dict) and self._mentions_missing_waypoint(
                episode.get("intent")
            ):
                episode["intent"] = "[superseded by current observations]"
                episode["waypoint_guidance_omitted"] = True
        last_policy = context.get("last_policy")
        if isinstance(last_policy, dict):
            if self._mentions_missing_waypoint(last_policy.get("intent")):
                last_policy["intent"] = "[superseded by current observations]"
            if "source" in last_policy:
                last_policy.pop("source", None)
                last_policy.pop("source_truncated", None)
                last_policy["source_omitted"] = (
                    "required a waypoint the current brief does not provide"
                )
        stuck = context.get("stuck_analysis")
        if isinstance(stuck, dict) and self._mentions_missing_waypoint(stuck.get("last_intent")):
            stuck["last_intent"] = "[superseded by current observations]"
        reflection = context.get("last_reflection")
        if isinstance(reflection, dict) and self._mentions_missing_waypoint(reflection):
            context["last_reflection"] = {
                "turn": reflection.get("turn"),
                "turns_ago": reflection.get("turns_ago"),
                "summary": (
                    "[previous reflection required a waypoint that is not currently available]"
                ),
                "stale_for_active_quest": True,
            }
        context["waypoint_guidance_reset"] = {
            "reason": "the current brief has no target waypoint; use live objective evidence",
        }
        if brief.get("preferred_heading"):
            context["waypoint_guidance_reset"]["preferred_heading"] = brief[
                "preferred_heading"
            ]
        return True

    def _live_decision_brief(
        self,
        active_quests: list[dict],
        situation: dict,
        *,
        stale_review: dict | None = None,
        last_report: dict | None = None,
        replan_reason: str | None = None,
        previous_error: str = "",
        diagnosis: list[str] | None = None,
        work_plan_focus: dict | None = None,
        last_reflection: dict | None = None,
        dialog: dict | None = None,
        avoid_positions: list[list[float]] | None = None,
        unsafe_recent_death_targets: list[dict] | None = None,
    ) -> dict:
        """Summarize current live constraints so stale plans cannot outrank them."""
        death_avoid_areas = list(avoid_positions or [])

        def in_recent_death_area(position: object) -> bool:
            return _point_in_death_area(
                position,
                death_avoid_areas,
                radius_yards=self.limits.death_hazard_radius_yards,
            )

        unsafe_death_targets: list[dict] = []
        unsafe_target_keys: set[tuple] = set()

        def remember_unsafe_target(record: dict) -> None:
            key = (
                record.get("quest_id"),
                record.get("entry"),
                str(record.get("name") or "").casefold(),
                str(record.get("reason") or ""),
            )
            if key in unsafe_target_keys:
                return
            unsafe_target_keys.add(key)
            unsafe_death_targets.append(record)

        for item in unsafe_recent_death_targets or []:
            if isinstance(item, dict):
                remember_unsafe_target(dict(item))

        situation_quests = {}
        for quest in situation.get("active_quests") or []:
            if not isinstance(quest, dict) or quest.get("quest_id") is None:
                continue
            quest_copy = dict(quest)
            if death_avoid_areas:
                for field in (
                    "observed_creature_matches",
                    "prior_sightings",
                    "related_area_sightings",
                ):
                    items = quest_copy.get(field)
                    if not isinstance(items, list):
                        continue
                    kept = []
                    for item in items:
                        if isinstance(item, dict) and in_recent_death_area(
                            item.get("position")
                        ):
                            remember_unsafe_target(
                                {
                                    "quest_id": quest_copy.get("quest_id"),
                                    "name": item.get("name"),
                                    "entry": item.get("entry"),
                                    "reason": "previous_sighting_in_recent_death_area",
                                }
                            )
                            continue
                        kept.append(item)
                    quest_copy[field] = kept
            situation_quests[quest_copy.get("quest_id")] = quest_copy
        completed_objectives = [quest for quest in active_quests if quest.get("complete")]
        remaining_targets = []
        completed_targets = []
        for quest in active_quests:
            if not isinstance(quest, dict):
                continue
            quest_id = quest.get("quest_id")
            for objective in quest.get("objective_progress") or []:
                if not isinstance(objective, dict) or not int(objective.get("required") or 0):
                    continue
                target = {
                    "quest_id": quest_id,
                    "label": objective.get("label", ""),
                    "kind": objective.get("kind"),
                    "creature_id": objective.get("creature_id"),
                    "item_id": objective.get("item_id"),
                    "current": objective.get("current"),
                    "required": objective.get("required"),
                    "remaining": objective.get("remaining"),
                }
                bucket = completed_targets if objective.get("complete") else remaining_targets
                bucket.append(target)

        brief: dict = {}
        if work_plan_focus:
            brief["work_plan_focus"] = work_plan_focus
        if diagnosis:
            brief["diagnosis"] = [_clip_text(note, 280) for note in diagnosis[:3]]
        open_reward = (
            dialog
            if isinstance(dialog, dict) and dialog.get("kind") == "offer_reward"
            else None
        )
        if open_reward:
            brief["open_dialog"] = {
                "kind": "offer_reward",
                "quest_id": open_reward.get("quest_id"),
                "guid": open_reward.get("guid"),
                "title": open_reward.get("title", ""),
            }
        open_quest_list = None
        if isinstance(dialog, dict) and dialog.get("kind") in (
            "gossip",
            "quest_list",
            "quest_details",
        ):
            active_ids = {
                quest.get("quest_id")
                for quest in active_quests
                if isinstance(quest, dict) and quest.get("quest_id") is not None
            }
            offers = dialog.get("quests") or dialog.get("quest_items") or []
            offered_ids = []
            if isinstance(dialog.get("quest_id"), int):
                offered_ids.append(dialog["quest_id"])
            for offer in offers:
                quest_id = offer.get("quest_id") if isinstance(offer, dict) else offer
                if isinstance(quest_id, int):
                    offered_ids.append(quest_id)
            offered_ids = list(dict.fromkeys(offered_ids))
            active_offers = [quest_id for quest_id in offered_ids if quest_id in active_ids]
            fresh_offers = [quest_id for quest_id in offered_ids if quest_id not in active_ids]
            if active_offers or fresh_offers:
                open_quest_list = {
                    "kind": dialog.get("kind"),
                    "guid": dialog.get("guid"),
                    "active_quest_ids": active_offers,
                    "fresh_offer_ids": fresh_offers,
                }
                brief["open_quest_dialog"] = dict(open_quest_list)
        direction_hints = [
            {
                "quest_id": quest.get("quest_id"),
                "title": quest.get("title", ""),
                "directions": quest.get("direction_hints") or [],
                "speak_with": quest.get("speak_with") or [],
            }
            for quest in active_quests
            if isinstance(quest, dict) and quest.get("direction_hints")
        ]
        if direction_hints:
            brief["direction_hints"] = direction_hints[:3]
        if isinstance(last_reflection, dict) and last_reflection.get("turn") is not None:
            brief["reflection_followup"] = {
                key: last_reflection.get(key)
                for key in ("turns_ago", "summary", "diagnosis", "next_test")
                if last_reflection.get(key) is not None
            }
        if active_quests:
            brief["active_quest_ids_in_log"] = [
                quest.get("quest_id")
                for quest in active_quests
                if isinstance(quest, dict) and quest.get("quest_id") is not None
            ]
        health = situation.get("health") or {}
        health_current = health.get("current")
        health_max = health.get("max")
        low_health = (
            isinstance(health_current, (int, float))
            and isinstance(health_max, (int, float))
            and health_max > 0
            and 0 < health_current <= health_max * 0.35
        )
        if low_health:
            brief["low_health"] = {
                "current": int(health_current),
                "max": int(health_max),
            }
        attackers = [
            attacker
            for attacker in (situation.get("attackers") or [])[:4]
            if isinstance(attacker, dict)
        ]
        attacker_names = ", ".join(
            str(attacker.get("name") or "attacker") for attacker in attackers
        )
        if attackers:
            brief["attackers"] = attackers
        visible_vendors = [
            vendor
            for vendor in (situation.get("visible_vendors") or [])[:3]
            if isinstance(vendor, dict)
        ]
        if visible_vendors:
            brief["visible_vendors"] = [
                {
                    key: vendor.get(key)
                    for key in ("guid", "name", "distance")
                    if vendor.get(key) is not None
                }
                for vendor in visible_vendors
            ]
        known_vendors = [
            vendor
            for vendor in (situation.get("known_vendors") or [])[:3]
            if isinstance(vendor, dict)
        ]
        if known_vendors:
            brief["known_vendors"] = [
                {
                    key: vendor.get(key)
                    for key in ("name", "entry", "yards", "bearing", "position")
                    if vendor.get(key) is not None
                }
                for vendor in known_vendors
            ]
        visible_repairers = [
            repairer
            for repairer in (situation.get("visible_repairers") or [])[:3]
            if isinstance(repairer, dict)
        ]
        if visible_repairers:
            brief["visible_repairers"] = [
                {
                    key: repairer.get(key)
                    for key in ("guid", "name", "distance")
                    if repairer.get(key) is not None
                }
                for repairer in visible_repairers
            ]
        known_repairers = [
            repairer
            for repairer in (situation.get("known_repairers") or [])[:3]
            if isinstance(repairer, dict)
        ]
        if known_repairers:
            brief["known_repairers"] = [
                {
                    key: repairer.get(key)
                    for key in ("name", "entry", "yards", "bearing", "position")
                    if repairer.get(key) is not None
                }
                for repairer in known_repairers
            ]
        broken_equipment = [
            item
            for item in (situation.get("broken_equipment") or [])[:6]
            if isinstance(item, dict)
        ]
        if broken_equipment:
            brief["broken_equipment"] = broken_equipment
            if visible_repairers:
                repairer = visible_repairers[0]
                distance = repairer.get("distance")
                brief["repairer_waypoint"] = {
                    key: repairer.get(key)
                    for key in ("guid", "name", "position", "distance")
                    if repairer.get(key) is not None
                }
                if isinstance(distance, (int, float)) and distance > 120:
                    brief["repairer_waypoint"]["requires_continued_movement"] = True
            elif known_repairers:
                repairer = known_repairers[0]
                distance = repairer.get("yards")
                brief["repairer_waypoint"] = {
                    key: repairer.get(key)
                    for key in ("name", "position", "yards", "bearing")
                    if repairer.get(key) is not None
                }
                if isinstance(distance, (int, float)) and distance > 120:
                    brief["repairer_waypoint"]["requires_continued_movement"] = True
        recent_attackers = [
            attacker
            for attacker in (situation.get("recent_attackers") or [])[:5]
            if isinstance(attacker, dict)
        ]
        if recent_attackers:
            brief["recent_attackers"] = recent_attackers
        last_result_object = (
            _result_object(last_report.get("result"))
            if isinstance(last_report, dict)
            else None
        )
        last_result_reason = str(
            (last_result_object or {}).get("reason") or ""
        ).casefold()
        inventory_full_failure = last_result_reason == "inventory_full" or any(
            isinstance(failure, dict)
            and str(failure.get("reason") or "").casefold() == "inventory_full"
            for failure in (
                (last_report.get("failed_actions") or [])
                if isinstance(last_report, dict)
                else []
            )
        )
        operative_texts = [
            last_result_reason,
            str(replan_reason or ""),
            str((last_report or {}).get("detail") or "")
            if isinstance(last_report, dict)
            else "",
        ]
        if isinstance(work_plan_focus, dict):
            operative_texts.extend(
                str(work_plan_focus.get(key) or "")
                for key in ("objective", "step_text", "fallback")
            )
        if isinstance(last_reflection, dict):
            operative_texts.extend(
                str(last_reflection.get(key) or "")
                for key in ("summary", "diagnosis", "next_test")
            )
        claimed_hostiles = _mentions_hostility(" ".join(operative_texts))
        hostility_reassessment = ""
        if claimed_hostiles and not attackers:
            if recent_attackers:
                recent_parts = []
                for attacker in recent_attackers[:3]:
                    label = attacker.get("name") or attacker.get("guid") or "unknown"
                    age = attacker.get("last_seen_seconds_ago")
                    recent_parts.append(
                        f"{label} ({float(age):g}s ago)"
                        if isinstance(age, (int, float))
                        else str(label)
                    )
                recent_text = "Recently observed attackers: " + ", ".join(recent_parts) + "."
            else:
                recent_text = (
                    "No attacker has been observed damaging this character in the recent journal."
                )
            hostility_reassessment = (
                "No active attacker is observed (g.me['attackers'] is empty), although current "
                "plan or feedback text mentions hostiles. npc_flags only describes quest/service "
                "interaction metadata and is never a hostility test, whether zero or nonzero. "
                + recent_text
                + " Judge danger from active or recent attackers, health and active quest targets, "
                "then continue the travel or search policy instead of returning needs_replan for "
                "every nearby unit."
            )
            brief["hostility_reassessment"] = hostility_reassessment
        observed_creature_matches = []
        for quest in active_quests[:3]:
            if not isinstance(quest, dict):
                continue
            situation_quest = situation_quests.get(quest.get("quest_id")) or {}
            for match in situation_quest.get("observed_creature_matches") or []:
                if isinstance(match, dict):
                    if in_recent_death_area(match.get("position")):
                        remember_unsafe_target(
                            {
                                "quest_id": quest.get("quest_id"),
                                "name": match.get("name"),
                                "entry": match.get("entry"),
                                "reason": "previous_sighting_in_recent_death_area",
                            }
                        )
                        continue
                    observed_creature_matches.append(
                        {"quest_id": quest.get("quest_id"), **match}
                    )
        if observed_creature_matches:
            brief["observed_creature_matches"] = observed_creature_matches[:4]
        preferred_heading = next(
            (
                hint
                for quest in active_quests
                if isinstance(quest, dict)
                for hint in (quest.get("direction_hints") or [])
            ),
            None,
        )
        blocked_headings: list[str] = []
        for heading in [
            *(situation.get("blocked_explore_headings") or []),
            *_recent_blocked_explore_headings(last_report),
        ]:
            if (
                isinstance(heading, str)
                and heading in _COMPASS_HEADINGS
                and heading not in blocked_headings
            ):
                blocked_headings.append(heading)
        unsafe_preferred_heading = None
        if blocked_headings:
            brief["blocked_explore_headings"] = blocked_headings[:4]
            safe_headings = _safe_explore_headings(
                blocked_headings, situation.get("recent_explore_headings")
            )
            if safe_headings:
                brief["safe_explore_headings"] = safe_headings[:4]
                brief["safe_explore_heading"] = safe_headings[0]
        if preferred_heading and preferred_heading in blocked_headings:
            unsafe_preferred_heading = preferred_heading
            preferred_heading = None
            brief["unsafe_preferred_heading"] = unsafe_preferred_heading
        suggested_target_waypoint = _nearest_target_sighting(
            active_quests, list(situation_quests.values())
        )
        if suggested_target_waypoint and in_recent_death_area(
            {
                axis: suggested_target_waypoint.get(axis)
                for axis in ("x", "y", "z")
            }
        ):
            remember_unsafe_target(
                {
                    "quest_id": suggested_target_waypoint.get("quest_id"),
                    "name": suggested_target_waypoint.get("name"),
                    "entry": suggested_target_waypoint.get("entry"),
                    "reason": "prior_sighting_in_recent_death_area",
                }
            )
            suggested_target_waypoint = None
        if not suggested_target_waypoint:
            for match in observed_creature_matches:
                point = match.get("position") or {}
                if not match.get("direct_target_match") or not all(
                    isinstance(point.get(axis), (int, float)) for axis in ("x", "y", "z")
                ):
                    continue
                position = {
                    axis: round(float(point[axis]), 1) for axis in ("x", "y", "z")
                }
                if in_recent_death_area(position):
                    remember_unsafe_target(
                        {
                            "quest_id": match.get("quest_id"),
                            "name": match.get("name"),
                            "entry": match.get("entry"),
                            "reason": "previous_sighting_in_recent_death_area",
                        }
                    )
                    continue
                suggested_target_waypoint = {
                    "quest_id": match.get("quest_id"),
                    "name": match.get("name"),
                    "entry": match.get("entry"),
                    **position,
                    "position": position,
                    "yards": match.get("yards"),
                    "bearing": match.get("bearing"),
                    "purpose": "engage",
                    "direct_target_match": True,
                    "note": (
                        "client-observed prior location whose name appears in the active "
                        "quest objective; move there and confirm with g.nearby"
                    ),
                }
                break
        suggested_search_waypoint = None
        if not preferred_heading and not suggested_target_waypoint:
            for quest in active_quests[:3]:
                if not isinstance(quest, dict) or quest.get("complete"):
                    continue
                anchors = (
                    (situation_quests.get(quest.get("quest_id")) or {}).get(
                        "related_area_sightings"
                    )
                    or []
                )
                if not anchors:
                    continue
                anchor = anchors[0]
                point = anchor.get("position") or {}
                if not all(
                    isinstance(point.get(axis), (int, float)) for axis in ("x", "y", "z")
                ):
                    continue
                if in_recent_death_area(point):
                    remember_unsafe_target(
                        {
                            "quest_id": quest.get("quest_id"),
                            "name": anchor.get("name"),
                            "entry": anchor.get("entry"),
                            "reason": "previous_sighting_in_recent_death_area",
                        }
                    )
                    continue
                suggested_search_waypoint = {
                    "quest_id": quest.get("quest_id"),
                    "name": anchor.get("name"),
                    "entry": anchor.get("entry"),
                    "x": round(float(point["x"]), 1),
                    "y": round(float(point["y"]), 1),
                    "z": round(float(point["z"]), 1),
                    "position": {
                        "x": round(float(point["x"]), 1),
                        "y": round(float(point["y"]), 1),
                        "z": round(float(point["z"]), 1),
                    },
                    "yards": anchor.get("yards"),
                    "bearing": anchor.get("bearing"),
                    "prior_quest_id": anchor.get("prior_quest_id"),
                    "note": (
                        "observed prior location near the same landmark; use only as a "
                        "place anchor, not as the active target"
                    ),
                }
                break
        if not suggested_target_waypoint:
            for match in observed_creature_matches:
                point = match.get("position") or {}
                if not all(
                    isinstance(point.get(axis), (int, float)) for axis in ("x", "y", "z")
                ):
                    continue
                position = {
                    axis: round(float(point[axis]), 1) for axis in ("x", "y", "z")
                }
                if in_recent_death_area(position):
                    remember_unsafe_target(
                        {
                            "quest_id": match.get("quest_id"),
                            "name": match.get("name"),
                            "entry": match.get("entry"),
                            "reason": "previous_sighting_in_recent_death_area",
                        }
                    )
                    continue
                suggested_search_waypoint = {
                    "quest_id": match.get("quest_id"),
                    "name": match.get("name"),
                    "entry": match.get("entry"),
                    "x": position["x"],
                    "y": position["y"],
                    "z": position["z"],
                    "position": position,
                    "yards": match.get("yards"),
                    "bearing": match.get("bearing"),
                    "source": "observed_creature_match",
                    "note": (
                        "client-observed prior location of a creature whose name matches the "
                        "quest text; use as a search waypoint, not proof of a live target"
                    ),
                }
                preferred_heading = None
                break
        visible_target_ids = sorted(
            {
                int(objective["creature_id"])
                for quest in active_quests
                if isinstance(quest, dict)
                and not quest.get("complete")
                and (situation_quests.get(quest.get("quest_id")) or {}).get(
                    "visible_matches"
                )
                for objective in (quest.get("objective_progress") or [])
                if isinstance(objective, dict)
                and objective.get("creature_id")
                and objective.get("complete") is False
            }
        )
        if visible_target_ids:
            brief["visible_targets_present"] = True
        elif suggested_target_waypoint:
            brief["suggested_target_waypoint"] = suggested_target_waypoint
        elif preferred_heading:
            brief["preferred_heading"] = preferred_heading
        elif suggested_search_waypoint:
            brief["suggested_search_waypoint"] = suggested_search_waypoint
        if unsafe_death_targets:
            brief["unsafe_recent_death_targets"] = unsafe_death_targets[:4]
        if active_quests:
            projected_quests = []
            for quest in active_quests[:3]:
                if not isinstance(quest, dict):
                    continue
                projected = {
                    key: quest.get(key)
                    for key in (
                        "quest_id",
                        "title",
                        "complete",
                        "objective_text",
                        "direction_hints",
                        "objective_progress",
                        "speak_with",
                        "speak_with_role",
                    )
                    if quest.get(key) not in (None, [], "")
                }
                situation_quest = situation_quests.get(quest.get("quest_id")) or {}
                if situation_quest.get("observed_creature_matches"):
                    projected["observed_creature_matches"] = [
                        match
                        for match in situation_quest["observed_creature_matches"][:3]
                        if not in_recent_death_area(match.get("position"))
                    ] or []
                    if not projected["observed_creature_matches"]:
                        projected.pop("observed_creature_matches", None)
                projected_quests.append(projected)
            brief["active_quests"] = projected_quests
        if completed_objectives:
            brief["completed_quests"] = [
                {
                    key: quest.get(key)
                    for key in ("quest_id", "title", "speak_with", "direction_hints")
                    if quest.get(key) not in (None, [], "")
                }
                for quest in completed_objectives[:3]
            ]
        if remaining_targets:
            brief["remaining_objective_targets"] = remaining_targets[:6]
        if completed_targets:
            brief["completed_objective_targets"] = completed_targets[:6]
        if completed_targets and remaining_targets:
            completed_ids = sorted(
                {
                    int(target["creature_id"])
                    for target in completed_targets
                    if target.get("creature_id")
                }
            )
            remaining_ids = sorted(
                {
                    int(target["creature_id"])
                    for target in remaining_targets
                    if target.get("creature_id")
                }
            )
            if completed_ids and remaining_ids:
                brief["partial_objective_note"] = (
                    f"Query only remaining objective creature_id(s) {remaining_ids}; exclude "
                    f"completed creature_id(s) {completed_ids} from searches and kill loops."
                )
        instruction = ""
        if visible_target_ids:
            instruction = (
                "A remaining quest target is already visible. Being within g.nearest's 150-yard "
                "search radius does not mean melee range: move to the target's observed position "
                "until arrived, face it, call g.attack, and cast an offensive damage spell (not a "
                "healing spell), then loop until it dies or is looted. "
                "Do not return target_found or target_observed while it is alive"
            )
        elif suggested_target_waypoint:
            target_name = suggested_target_waypoint.get("name") or "target"
            if suggested_target_waypoint.get("purpose") == "turn_in":
                instruction = (
                    "On the no-visible-target branch, call g.move_to("
                    f"{suggested_target_waypoint['x']}, {suggested_target_waypoint['y']}, "
                    f"{suggested_target_waypoint['z']}) to return to the prior observed "
                    f"{target_name} location, refresh with g.nearest(name={target_name!r}), "
                    f"and turn in quest {suggested_target_waypoint.get('quest_id')} with "
                    "g.complete_quest(npc, quest_id) and the reward steps"
                )
            elif suggested_target_waypoint.get("purpose") == "interact":
                instruction = (
                    "On the no-visible-target branch, call g.move_to("
                    f"{suggested_target_waypoint['x']}, {suggested_target_waypoint['y']}, "
                    f"{suggested_target_waypoint['z']}) to return to the prior observed "
                    f"{target_name} location, then refresh with g.nearest(name={target_name!r}) "
                    "and use g.talk_to(npc) or the appropriate quest interaction. Do not attack "
                    "a friendly quest NPC"
                )
            else:
                instruction = (
                    "On the no-visible-target branch, call g.move_to("
                    f"{suggested_target_waypoint['x']}, {suggested_target_waypoint['y']}, "
                    f"{suggested_target_waypoint['z']}) to return to the prior observed "
                    f"{target_name} location. If a live target appears after moving, face it, "
                    "attack, cast an offensive spell and finish the fight in the same policy; "
                    "never return target_observed while it is alive because the next model turn "
                    "may be a minute away"
                )
        elif preferred_heading:
            instruction = (
                f"On the no-visible-target branch, call g.explore('{preferred_heading}', 120, "
                "stop_on_discovery=True) and keep that heading until a discovery, blocked path "
                "or target appears"
            )
        elif suggested_search_waypoint:
            instruction = (
                "On the no-visible-target branch, call g.move_to("
                f"{suggested_search_waypoint['x']}, {suggested_search_waypoint['y']}, "
                f"{suggested_search_waypoint['z']})"
            )
            if str(suggested_search_waypoint.get("bearing") or "") not in blocked_headings:
                instruction += (
                    " or g.explore("
                    f"'{suggested_search_waypoint['bearing']}', 150, stop_on_discovery=True)"
                )
            instruction += ". This is an observed place anchor, not the target"
        elif any(
            isinstance(quest, dict)
            and quest.get("complete") is False
            and quest.get("item_targets")
            and not quest.get("kill_targets")
            and not _quest_npc_is_current_goal(quest)
            for quest in active_quests
        ):
            matches = []
            item_labels = []
            for quest in active_quests:
                if not isinstance(quest, dict) or quest.get("complete"):
                    continue
                if (
                    not quest.get("item_targets")
                    or quest.get("kill_targets")
                    or _quest_npc_is_current_goal(quest)
                ):
                    continue
                for target in quest.get("objective_progress") or []:
                    if (
                        isinstance(target, dict)
                        and target.get("kind") == "item"
                        and target.get("complete") is False
                        and target.get("label")
                    ):
                        item_labels.append(str(target["label"]))
                situation_quest = situation_quests.get(quest.get("quest_id")) or {}
                matches.extend(situation_quest.get("observed_creature_matches") or [])
            match_text = _format_observed_creature_matches(matches)
            label_text = ", ".join(dict.fromkeys(item_labels))
            instruction = (
                "No target waypoint is known. The required quest item"
                + (f" ({label_text})" if label_text else "")
                + " is an inventory item, not a visible world object; do not pass its name or "
                "item_id to g.nearest, g.nearby or g.sightings. Read the quest objective and "
                "details for the creature or place that supplies it."
            )
            if match_text:
                instruction += (
                    f" Client-observed creatures whose names match the quest text: {match_text}. "
                    "Use them only as search/source evidence, verify with g.nearby(name=...), "
                    "and confirm the count changes after looting."
                )
            else:
                instruction += (
                    " Compare the quest details with situation.recent_creature_sightings, then "
                    "use g.sightings and g.nearest to find and engage the matching creature."
                )
            instruction += (
                " Do not return to the turn-in NPC until the item count is complete"
            )
        if unsafe_death_targets:
            names = list(
                dict.fromkeys(
                    str(item.get("name"))
                    for item in unsafe_death_targets
                    if item.get("name")
                )
            )[:3]
            target_text = f" for {', '.join(names)}" if names else ""
            note = (
                f"Previously observed target location(s){target_text} are inside a recorded "
                "recent death area and were excluded from target and search waypoint "
                "suggestions. Do not travel back there unchanged; choose a safer target, "
                "visible quest giver, or preparation and update the work_plan."
            )
            prefix = f"{instruction.rstrip('. ')}. " if instruction.strip() else ""
            instruction = f"{prefix}{note}".strip()
        if blocked_headings:
            heading_text = ", ".join(repr(heading) for heading in blocked_headings[:3])
            note = (
                f"The last exploration along {heading_text} was blocked by a recorded recent "
                "death area. Do not repeat that heading from this position; choose a "
                "different heading or observed waypoint and update the work_plan."
            )
            prefix = f"{instruction.rstrip('. ')}. " if instruction.strip() else ""
            instruction = f"{prefix}{note}".strip()
        observed_match_text = _format_observed_creature_matches(observed_creature_matches)
        if observed_match_text and "Client-observed creatures whose names match" not in instruction:
            if instruction:
                instruction = instruction.rstrip(". ") + ". "
            instruction += (
                f"Client-observed creatures matching quest-text words: {observed_match_text}; "
                "use them as search/source clues, verify with g.nearby, and do not treat an "
                "inventory item name as a creature"
            )
        objective_npc_targets = []
        for quest in active_quests[:3]:
            if not isinstance(quest, dict) or not _quest_npc_is_current_goal(quest):
                continue
            for name in (quest.get("speak_with") or [])[:3]:
                if str(name).strip():
                    objective_npc_targets.append(
                        f"{str(name).strip()} (quest {quest.get('quest_id')})"
                    )
        if objective_npc_targets:
            if instruction:
                instruction = instruction.rstrip(". ") + ". "
            instruction += (
                "Current quest objective NPC target(s): "
                + ", ".join(dict.fromkeys(objective_npc_targets))
                + ". Find that exact NPC with g.nearest/g.sightings(name=...), move there and "
                "use talk_to; do not substitute a name that appears only inside a possessive "
                "item label"
            )
        if instruction:
            target_ids = sorted(
                {
                    int(target["creature_id"])
                    for target in remaining_targets
                    if target.get("creature_id")
                }
            )
            if target_ids:
                instruction += f", then re-check g.nearest(entry={target_ids})"
            if "g.move_to(" in instruction:
                instruction += (
                    ". Each g.move_to call is capped at 120 path yards and may return "
                    "partial; treat partial as progress and continue from the new position"
                )
            brief["policy_instruction"] = instruction + "."
        if open_reward:
            reward_guid = open_reward.get("guid")
            reward_quest = open_reward.get("quest_id")
            brief["policy_instruction"] = (
                f"A reward offer for quest {reward_quest} is already open. Do not call talk_to "
                f"again. Call g.choose_reward({reward_guid!r}, {reward_quest!r}, 0) or choose "
                "another offered choice index in this policy."
            )
        elif open_quest_list:
            active_offers = open_quest_list["active_quest_ids"]
            fresh_offers = open_quest_list["fresh_offer_ids"]
            if active_offers:
                note = (
                    f"The open quest dialog includes active quest(s) {active_offers} that are "
                    "already in g.quest_log. Do not call talk_to again; if this NPC is their "
                    "current speak_with objective or turn-in target, call g.complete_quest(npc, "
                    "quest_id) and handle request_items or offer_reward."
                )
                if fresh_offers:
                    note += (
                        f" Accept fresh offer(s) {fresh_offers} not in g.quest_log after "
                        "handling the active quest."
                    )
            else:
                note = (
                    f"The open quest dialog offers fresh quest(s) {fresh_offers}. Do not call "
                    "talk_to again or return this dialog unchanged; call g.accept_quest(npc, "
                    f"{fresh_offers[0]}) in this policy."
                )
            brief["policy_instruction"] = note
        if attackers:
            attacker_note = (
                f" Active attackers: {attacker_names}. Do not return this policy while they "
                "remain alive; fight them or move out of range and re-check g.me['attackers'] "
                "before returning."
            )
            if brief.get("policy_instruction"):
                brief["policy_instruction"] += attacker_note
            else:
                brief["policy_instruction"] = attacker_note.strip()
        if hostility_reassessment:
            if brief.get("policy_instruction"):
                brief["policy_instruction"] += " " + hostility_reassessment
            else:
                brief["policy_instruction"] = hostility_reassessment
        slot_instruction = ""
        if inventory_full_failure:
            brief["inventory_full"] = True
            slot_instruction = (
                "The previous reward attempt failed inventory_full. Free at least one bag slot "
                "in this same policy before retrying: read g.inventory_details['items'], choose "
                "a low-value stack whose category is not 'Quest item' and whose "
                "required_by_active_quest is false, and empty it by omitting count or passing "
                "that stack's own count to g.destroy_item or g.sell_item (sell only if "
                "g.visible_vendors is non-empty). item['count'] aggregates stacks, so when an "
                "entry has multiple entries in item['guids'], empty each stack GUID separately. "
                "A partial stack reduction does not free a slot. Check the "
                "completed quest's quest_log_entries rewards so enough slots are free for all "
                "granted items, then call g.complete_quest, g.request_reward and "
                "g.choose_reward."
            )
            if brief.get("policy_instruction"):
                brief["policy_instruction"] = (
                    slot_instruction + " " + brief["policy_instruction"]
                )
            else:
                brief["policy_instruction"] = slot_instruction

        repair_instruction = ""
        if broken_equipment:
            labels = ", ".join(
                str(item.get("name") or item.get("entry") or item.get("guid"))
                for item in broken_equipment[:4]
            )
            repair_location = ""
            if visible_repairers:
                repairer = visible_repairers[0]
                position = repairer.get("position") or {}
                repair_location = (
                    f" A repairer is visible: {repairer.get('name') or 'repairer'} at "
                    f"({position.get('x')}, {position.get('y')}, {position.get('z')}), "
                    f"{repairer.get('distance')} yards away; move within 5 yards."
                )
            elif known_repairers:
                repairer = known_repairers[0]
                position = repairer.get("position") or {}
                repair_location = (
                    f" No repairer is visible; a client-observed repairer was previously "
                    f"seen: {repairer.get('name') or 'repairer'} at "
                    f"({position.get('x')}, {position.get('y')}, {position.get('z')}), "
                    f"{repairer.get('yards')} yards {repairer.get('bearing')}. Do not stop "
                    "because g.nearest(can_repair=True) is empty: move to "
                    "g.decision_brief['repairer_waypoint']['position'] first."
                )
            repair_instruction = (
                f"Broken equipped gear observed: {labels}. Broken weapons cannot satisfy "
                "weapon-ability requirements and broken armor loses its benefits."
                f"{repair_location} Check repairers with g.visible_repairers, "
                "g.nearby(can_repair=True) or g.sightings(can_repair=True); can_repair=True "
                "is sufficient, so do not add an unrelated npc_flags filter. Each g.move_to "
                "call is capped at 120 path yards: while g.time_remaining > 10, keep calling "
                "g.move_to on the same waypoint while result == 'partial'; only after arrival "
                "confirm g.nearby(can_repair=True) within 5 yards and call "
                "g.repair_item(equipment_guid, vendor=vendor) or g.repair_items(vendor=vendor). "
                "Repair spends g.me['money'] but does not require a free bag slot; if "
                "g.me['money'] is low, sell a low-value non-quest item from "
                "g.inventory_details['items'] to a visible vendor (destroying gives no coin), "
                "then repair again."
            )
            if brief.get("policy_instruction"):
                brief["policy_instruction"] = (
                    repair_instruction + " " + brief["policy_instruction"]
                )
            else:
                brief["policy_instruction"] = repair_instruction

        attack_awareness_note = ""
        if recent_attackers:
            brief["attack_awareness_required"] = True
            attacker_text = ", ".join(
                str(attacker.get("name") or attacker.get("guid") or "unknown attacker")
                for attacker in recent_attackers[:3]
            )
            prefix = f"Recent attacker(s) observed: {attacker_text}. " if attacker_text else ""
            attack_awareness_note = (
                prefix
                + "This character has recently been attacked in this area. "
                "Any travel or exploration policy must include an explicit attacker branch: "
                "read g.me['attackers'] or g.nearest(recent_attacker=True, alive=True), then "
                "fight until the attacker is dead/looted or move away and re-check safety before "
                "returning. The host rejects unguarded movement while recent attackers are "
                "known, because stopping for a new model reply would leave the character idle "
                "under attack."
            )
            if brief.get("policy_instruction"):
                brief["policy_instruction"] += " " + attack_awareness_note
            else:
                brief["policy_instruction"] = attack_awareness_note

        required_next = []
        if attack_awareness_note:
            required_next.append(attack_awareness_note)
        if attackers:
            required_next.append(
                f"You are currently under attack by {attacker_names}. Do not end a travel or "
                "search policy while they remain alive: engage them with the combat/loot loop "
                "or move away and re-check g.me['attackers'] before returning."
            )
        if hostility_reassessment:
            required_next.append(hostility_reassessment)
        if slot_instruction:
            required_next.append(slot_instruction)
        if repair_instruction:
            required_next.append(repair_instruction)
        if blocked_headings:
            heading_text = ", ".join(repr(heading) for heading in blocked_headings[:3])
            safe_heading = brief.get("safe_explore_heading")
            if safe_heading:
                safe_note = (
                    f" Use safe_explore_heading {safe_heading!r} or another heading from "
                    "safe_explore_headings, or an observed safe waypoint."
                )
            else:
                safe_note = (
                    " No unblocked compass fallback remains; choose an observed safe waypoint "
                    "or change the target or preparation."
                )
            required_next.append(
                f"The previous exploration along {heading_text} was blocked by a recent death "
                "area or unreachable terrain. Do not call g.explore on that heading again from "
                f"here; choose a different heading.{safe_note} Update the work_plan."
            )
        if unsafe_death_targets:
            names = list(
                dict.fromkeys(
                    str(item.get("name"))
                    for item in unsafe_death_targets
                    if item.get("name")
                )
            )[:3]
            target_text = f" for {', '.join(names)}" if names else ""
            required_next.append(
                f"Previously observed target location(s){target_text} are inside a recorded "
                "recent death area and were excluded from waypoint suggestions. Do not retry "
                "that area unchanged; look for safer targets, a visible quest giver, or "
                "preparation first."
            )
        for quest in active_quests[:3]:
            if not isinstance(quest, dict):
                continue
            quest_id = quest.get("quest_id")
            title = quest.get("title", "")
            situation_quest = situation_quests.get(quest_id) or {}
            hints = quest.get("direction_hints") or []
            if quest.get("complete"):
                npc = next(iter(quest.get("speak_with") or []), None)
                line = f"Quest {quest_id} {title} is complete; turn it in with complete_quest"
                if npc:
                    line += f" to {npc}"
                if hints:
                    line += (
                        f". Direction hint: {hints[0]}; if {npc or 'the NPC'} is unseen, "
                        f"call g.explore('{hints[0]}', 60, stop_on_discovery=False) first"
                    )
                required_next.append(line + ".")
                continue
            progress = [
                objective
                for objective in (quest.get("objective_progress") or [])
                if isinstance(objective, dict)
                and objective.get("complete") is False
                and int(objective.get("required") or 0) > 0
            ]
            if not progress:
                npc_names = [str(name) for name in (quest.get("speak_with") or []) if name]
                npc_role = str(quest.get("speak_with_role") or "").casefold()
                objective_text = _clip_text(quest.get("objective_text") or "", 240)
                line = f"Quest {quest_id} {title}: {objective_text}"
                if npc_names and npc_role == "objective":
                    line += (
                        f" Seek {', '.join(npc_names[:3])} with g.nearest or g.sightings; if "
                        "unseen, explore using map_view or quest directions and re-check."
                    )
                elif npc_names and npc_role == "turn_in":
                    line += (
                        f" {', '.join(npc_names[:3])} is the later turn-in NPC; complete the "
                        "objective first and do not return there yet."
                    )
                else:
                    line += " Follow objective_text from live client state."
                required_next.append(
                    line
                )
                continue
            parts = []
            for objective in progress[:4]:
                label = objective.get("label") or objective.get("kind") or "target"
                if objective.get("creature_id"):
                    parts.append(
                        f"{objective.get('current', 0)}/{objective.get('required', 0)} {label} "
                        f"(creature_id {objective.get('creature_id')}, "
                        f"remaining {objective.get('remaining')})"
                    )
                else:
                    item_label = objective.get("label")
                    label_text = f" {item_label}" if item_label else ""
                    parts.append(
                        f"{objective.get('current', 0)}/{objective.get('required', 0)} item "
                        f"{objective.get('item_id')}{label_text} "
                        f"(remaining {objective.get('remaining')})"
                    )
            line = f"Quest {quest_id} {title}: " + ", ".join(parts) + "."
            if (
                not quest.get("kill_targets")
                and quest.get("item_targets")
                and not _quest_npc_is_current_goal(quest)
            ):
                line += (
                    " The required item has no creature entry in the quest log; it is an "
                    "inventory item, not a creature or gameobject, so do not query its name or "
                    "item_id through g.nearest/g.nearby/g.sightings. Read the objective details "
                    "and compare them with client-observed creatures to identify the source; do "
                    "not farm an unrelated mob."
                )
                match_text = _format_observed_creature_matches(
                    situation_quest.get("observed_creature_matches") or []
                )
                if match_text:
                    line += (
                        f" Observed creatures matching quest-text words: {match_text}. Use "
                        "g.sightings(name=...) or move toward the last sighting, then verify with "
                        "g.nearby; these are clues, not proof of the exact named target."
                    )
                details = _clip_text(situation_quest.get("directions") or "", 360)
                if details:
                    line += f" Quest details: {details}"
            npc_names = [str(name) for name in (quest.get("speak_with") or []) if name]
            if npc_names and _quest_npc_is_current_goal(quest):
                line += (
                    f" Current objective NPC: {', '.join(npc_names[:3])}. Find that exact "
                    "client-observed NPC and use talk_to; a possessive item label does not "
                    "replace this target."
                )
            if npc_names and str(quest.get("speak_with_role") or "").casefold() == "turn_in":
                line += (
                    f" {', '.join(npc_names[:3])} is the turn-in NPC after this objective is "
                    "complete; do not return there yet."
                )
            ids = sorted(
                {
                    int(objective["creature_id"])
                    for objective in progress
                    if objective.get("creature_id")
                }
            )
            if situation_quest.get("visible_matches"):
                line += (
                    " Visible target match(es) are present now. Move to the target's observed "
                    "position until arrived (the 150-yard search radius is not melee range), "
                    "face it, call g.attack and cast an offensive damage spell, then loop until "
                    "the target is dead or looted; do not return "
                    "target_found or target_observed while a target is alive"
                )
                if ids:
                    line += f" (use g.nearest(entry={ids}, alive=True))"
                line += "."
            if not situation_quest.get("visible_matches"):
                if situation_quest.get("prior_sightings") or (
                    suggested_target_waypoint
                    and suggested_target_waypoint.get("quest_id") == quest_id
                    and suggested_target_waypoint.get("direct_target_match")
                ):
                    if (
                        suggested_target_waypoint
                        and suggested_target_waypoint.get("quest_id") == quest_id
                    ):
                        line += (
                            " Prior observed target sighting (not currently visible): "
                            f"{suggested_target_waypoint.get('name') or 'the target'} "
                            f"(entry {suggested_target_waypoint.get('entry')}) at "
                            f"({suggested_target_waypoint['x']}, "
                            f"{suggested_target_waypoint['y']}, "
                            f"{suggested_target_waypoint['z']}), "
                            f"{suggested_target_waypoint.get('yards')} yards "
                            f"{suggested_target_waypoint.get('bearing')}. Move there with "
                            "g.move_to(...) and re-check"
                        )
                        if ids:
                            line += f" only creature_id(s) {ids}"
                        line += (
                            "; if one is live, engage it in the same policy and do not return "
                            "target_observed while it is alive."
                        )
                    else:
                        line += (
                            " This target is not currently visible, but prior client sightings "
                            "exist; move to the nearest prior target sighting and re-check"
                        )
                        if ids:
                            line += f" only creature_id(s) {ids}"
                        line += "."
                else:
                    line += (
                        " None of these targets is visible here. Search with g.explore along a "
                        "compass heading from map_view, quest text or direction_hints (120-180 "
                        "yards in open terrain), keep that heading until a new discovery, "
                        "blocked path or target appears, then re-check"
                    )
                    if ids:
                        line += f" only creature_id(s) {ids}"
                    line += "; do not return target_not_observed without moving."
                    raw_quest_hints = quest.get("direction_hints") or []
                    quest_hints = [
                        hint for hint in raw_quest_hints if hint not in blocked_headings
                    ]
                    if quest_hints:
                        line += (
                            f" preferred_heading is '{quest_hints[0]}' from quest text; call "
                            f"g.explore('{quest_hints[0]}', 120, stop_on_discovery=True) and "
                            "keep that heading until a discovery, blocked path or target appears."
                        )
                    elif any(hint in blocked_headings for hint in raw_quest_hints):
                        line += (
                            " The quest direction hint points along a heading that was just "
                            "blocked by a recent death area; do not repeat that heading "
                            "unchanged. Choose a different heading from map_view or move to an "
                            "observed safe waypoint."
                        )
                        line += _heading_history_note(situation)
                    else:
                        line += (
                            " Quest direction_hints is empty; choose a literal heading from the "
                            "observed route or map_view instead of bailing out when hints are "
                            "missing."
                        )
                        line += _heading_history_note(situation)
                    related = situation_quest.get("related_area_sightings") or []
                    anchor_parts = []
                    for anchor in related[:2]:
                        point = anchor.get("position") or {}
                        if not all(
                            isinstance(point.get(axis), (int, float))
                            for axis in ("x", "y", "z")
                        ):
                            continue
                        anchor_parts.append(
                            f"{anchor.get('name') or 'prior target'} "
                            f"(entry {anchor.get('entry')}) {anchor.get('yards')} yards "
                            f"{anchor.get('bearing')} at ({round(float(point['x']), 1)}, "
                            f"{round(float(point['y']), 1)}, {round(float(point['z']), 1)}) "
                            f"from prior quest {anchor.get('prior_quest_id')}"
                        )
                    if anchor_parts:
                        line += (
                            " Prior client sightings at the same landmark (use as a place anchor, "
                            "not as the active target): " + "; ".join(anchor_parts) + "."
                        )
                    if (
                        suggested_search_waypoint
                        and suggested_search_waypoint.get("quest_id") == quest_id
                    ):
                        line += (
                            f" Suggested observed search waypoint: move_to("
                            f"{suggested_search_waypoint['x']}, "
                            f"{suggested_search_waypoint['y']}, "
                            f"{suggested_search_waypoint['z']}) or explore "
                            f"'{suggested_search_waypoint['bearing']}'."
                        )
            required_next.append(line)

        if stale_review:
            active_ids = [
                quest.get("quest_id")
                for quest in active_quests
                if isinstance(quest, dict) and quest.get("quest_id") is not None
            ]
            if stale_review.get("inventory_cleanup_satisfied"):
                brief["inventory_cleanup_satisfied"] = {
                    "free_slots": stale_review.get("inventory_free_slots"),
                    "total_slots": stale_review.get("inventory_total_slots"),
                    "step": stale_review.get("satisfied_work_step"),
                }
                if isinstance(stale_review.get("authority"), str):
                    required_next.append(stale_review["authority"])
            removed = any(
                stale_review.get(key)
                for key in (
                    "work_plan_cleared",
                    "strategy_cleared",
                    "omitted_stale_memories",
                    "stale_skills",
                )
            )
            if (
                removed
                and active_ids
                and not stale_review.get("inventory_cleanup_satisfied")
            ):
                required_next.append(
                    "Older completed-quest guidance was removed from active plans, memories or "
                    "skills. Base the next action only on the live quest text, objective_progress "
                    "and current observations for active quest(s) "
                    + ", ".join(str(qid) for qid in active_ids[:3])
                    + "."
                )
            if stale_review.get("latest_reflection_references_completed_targets"):
                required_next.append(
                    "The previous reflection mentioned targets from a completed quest; "
                    "replace it with a next_test grounded in the active quest text."
                )

        last_result_value = (
            (last_report or {}).get("result") if isinstance(last_report, dict) else None
        )
        if isinstance(last_result_value, str):
            try:
                last_result_value = json.loads(last_result_value)
            except json.JSONDecodeError:
                last_result_value = {}
        last_result_code = (
            str(last_result_value.get("result") or "").lower()
            if isinstance(last_result_value, dict)
            else ""
        )
        last_result_reason = (
            str(last_result_value.get("reason") or "").lower()
            if isinstance(last_result_value, dict)
            else ""
        )
        last_progress = (last_report or {}).get("progress") if isinstance(last_report, dict) else {}
        last_progress = last_progress if isinstance(last_progress, dict) else {}
        search_failure = last_result_code in (
            "target_not_observed",
            "no_targets_found",
            "no_search_destination",
        ) or (
            last_result_code in ("needs_replan", "replan", "blocked")
            and last_result_reason
            in ("target_not_observed", "not_observed", "no_targets_found")
        )
        if search_failure and float(last_progress.get("moved_yards") or 0.0) < 1.0:
            brief["must_move"] = True
            line = (
                "The last policy checked visibility without moving. Do not return "
                "target_not_observed again without moving: use g.explore or move to a known "
                "observed waypoint."
            )
            route_hint = _observed_route_hint(situation)
            if route_hint:
                point = route_hint["position"]
                line += (
                    f" Observed route anchor: {route_hint['yards']} yards "
                    f"{route_hint['bearing']} at ({point['x']}, {point['y']}, {point['z']}); "
                    "move_to it or explore that bearing."
                )
            required_next.append(line)
        if last_result_code == "partial":
            remaining = (
                last_result_value.get("remaining_yards")
                if isinstance(last_result_value, dict)
                else None
            )
            if isinstance(remaining, (int, float)) and remaining > 0:
                required_next.append(
                    f"The last policy stopped {float(remaining):g} path yards short of its "
                    "destination because g.move_to caps one call at 120 yards. Partial is "
                    "progress, not failure: from the new position, continue g.move_to on the "
                    "same destination until arrived (for example a short loop that breaks on "
                    "any non-partial result), then engage any visible quest target in that "
                    "same policy."
                )
        no_path_failure = last_result_code == "no_path" or any(
            isinstance(failure, dict)
            and (
                str(failure.get("result") or "").lower() == "no_path"
                or str(failure.get("reason") or "").lower()
                in ("no_path", "no route", "end is off the mesh")
                or "no reachable walkable point"
                in str(failure.get("reason") or "").lower()
            )
            for failure in (
                (last_report.get("failed_actions") or [])
                if isinstance(last_report, dict)
                else []
            )
        )
        if no_path_failure:
            required_next.append(
                "The previous movement destination or explore heading had no reachable path. "
                "Do not repeat the same guessed coordinates or blocked heading; choose a "
                "different literal compass heading from map_view, observed route or quest "
                "directions, or copy a position from a currently observed g.nearby/g.sightings "
                "object."
            )
        if last_result_code in ("target_found", "target_observed") and (
            visible_target_ids
            or any(target.get("creature_id") for target in remaining_targets)
        ):
            required_next.append(
                "The last policy found or observed a target and stopped. Engage it now: "
                "move into range, face it, call g.attack and cast an offensive spell if "
                "available, then loop until it dies or is looted. Do not return "
                "target_found or target_observed while a target is alive."
            )
        raw_failures = (
            (last_report or {}).get("failed_actions")
            if isinstance(last_report, dict)
            else None
        )
        stale_turn_in = last_result_code == "not_in_log" or any(
            isinstance(failure, dict)
            and failure.get("action") in ("complete_quest", "request_reward", "choose_reward")
            and str(failure.get("reason") or "") == "not_in_log"
            for failure in (raw_failures or [])
        )
        if stale_turn_in:
            brief["turn_in_already_finished"] = True
            required_next.append(
                "A turn-in or reward action was rejected because that quest is not in "
                "g.quest_log; it was probably already rewarded. Do not call complete_quest, "
                "request_reward or choose_reward for it again. Accept a new offer or choose "
                "a new objective."
            )
        if last_result_code == "rewarded":
            rewarded_quest_id = (
                last_result_value.get("quest_id")
                if isinstance(last_result_value, dict)
                else None
            )
            brief["quest_just_rewarded"] = {"quest_id": rewarded_quest_id}
            required_next.append(
                (f"Quest {rewarded_quest_id} " if rewarded_quest_id else "A quest ")
                + "reward was just received. That quest is no longer in g.quest_log: do not call "
                "complete_quest, request_reward or choose_reward for it again, and do not "
                "rerun the previous turn-in policy. Reassess visible quest givers, current "
                "offers, active quests and map_view for the next objective."
            )
        if open_reward:
            required_next.insert(
                0,
                f"A reward offer for quest {open_reward.get('quest_id')} is already open. "
                "Do not call talk_to again; call g.choose_reward with the open dialog's guid "
                "and quest id in this policy.",
            )
        elif open_quest_list:
            active_offers = open_quest_list["active_quest_ids"]
            fresh_offers = open_quest_list["fresh_offer_ids"]
            if active_offers:
                line = (
                    f"The open quest dialog lists active quest(s) {active_offers} already in "
                    "g.quest_log. Do not call talk_to again; call g.complete_quest(npc, "
                    "quest_id) for the active quest and handle request_items/offer_reward."
                )
                if fresh_offers:
                    line += (
                        f" Fresh offer(s) {fresh_offers} may be accepted after that."
                    )
            else:
                line = (
                    f"The open quest dialog offers fresh quest(s) {fresh_offers}. Do not call "
                    "talk_to again; call g.accept_quest(npc, quest_id) for an offered id not "
                    "in g.quest_log."
                )
            required_next.insert(0, line)
        if replan_reason:
            required_next.append(
                f"Tactical replan requested: {replan_reason}; update the work_plan step and "
                "choose one new concrete action."
            )
        if previous_error:
            required_next.append(f"Fix the previous rejection: {_clip_text(previous_error, 220)}")

        givers = [
            giver
            for giver in (situation.get("visible_quest_givers") or [])
            if isinstance(giver, dict) and giver.get("quest_marker") == "yellow_exclamation"
        ]
        if givers and (not active_quests or replan_reason or previous_error):
            brief["available_quest_givers"] = [
                {
                    key: giver.get(key)
                    for key in ("name", "quest_marker", "distance")
                    if giver.get(key) is not None
                }
                for giver in givers[:3]
            ]
            names = [giver.get("name", "") for giver in givers[:3]]
            if not active_quests:
                required_next.append(
                    f"No active quests. Visible yellow_exclamation quest giver(s): {names}; "
                    "talk to one and accept a new offer."
                )
            elif _replan_requires_new_route(replan_reason):
                required_next.append(
                    "The current objective is in a recent death area. Visible "
                    f"yellow_exclamation quest giver(s): {names}; consider talking to one "
                    "for a safer objective before retrying the blocked step."
                )
            else:
                required_next.append(
                    f"Visible yellow_exclamation quest giver(s): {names}; use g.talk_to(npc) "
                    "and g.accept_quest(npc, quest_id) to start a local quest if the current "
                    "objective is blocked."
                )
        if low_health:
            required_next.append(
                f"Health is low ({int(health_current)}/{int(health_max)}). Avoid pulling "
                "new enemies; use a healing spell if available or move out of combat and "
                "wait with g.sleep until health recovers before starting another fight."
            )
        if diagnosis:
            required_next = list(diagnosis[:2]) + required_next
        if required_next:
            brief["required_next"] = list(dict.fromkeys(required_next))[:8]
        return brief

    def _long_term_reasoning_due(self) -> bool:
        if self._clock() < self._next_long_term_reasoning_at:
            return False
        if self.client.dead:
            return False
        if self.client.attacking is not None:
            return False
        death_loop = len(self._recent_death_history()) >= max(
            1, self.limits.death_loop_runs
        )
        if death_loop and (self.api.me or {}).get("attackers"):
            return False
        me = self.client.me
        if me is not None:
            stats = me.unit_stats()
            health = stats.get("health") or 0
            max_health = stats.get("max_health") or 0
            if max_health > 0 and health < max_health * 0.6:
                return False
            player_level = int(stats.get("level") or 0)
        else:
            player_level = 0
        for unit in self.client.nearby(20):
            unit_level = int(unit.get("level") or 0)
            if player_level > 0 and unit_level > player_level + 5:
                continue
            if (
                unit.get("type") == "creature"
                and unit.get("alive") is True
                and int(unit.get("npc_flags") or 0) == 0
                and int(unit.get("faction_template") or 0) not in (31, 79, 80)
            ):
                if death_loop:
                    continue
                return False
        if isinstance(self.last_report, dict) and self.last_report.get("reason") == "interrupted":
            return False
        reflections = self.memory.recent_reflections(1)
        if reflections:
            episodes = self.memory.recent_episodes(1)
            if not episodes or int(episodes[-1].get("turn") or 0) <= int(
                reflections[-1].get("turn") or 0
            ):
                return False
        return True

    def _schedule_next_long_term_reasoning(self) -> None:
        interval = self.limits.long_term_reasoning_interval
        self._next_long_term_reasoning_at = (
            math.inf if interval is None or interval <= 0 else self._clock() + interval
        )

    def _recent_reflection_context(self) -> dict | None:
        reflections = self.memory.recent_reflections(1)
        if not reflections:
            return None
        reflection = reflections[-1]
        turn = int(reflection.get("turn") or 0)
        turns_ago = max(0, self.memory.turn - turn)
        if turns_ago > self.limits.reflection_followup_turns:
            return None
        return {
            "turn": turn,
            "turns_ago": turns_ago,
            "summary": _clip_text(reflection.get("summary", ""), 1000),
            "diagnosis": _clip_text(reflection.get("diagnosis", ""), 800) or None,
            "next_test": _clip_text(reflection.get("next_test", ""), 600) or None,
            "strategy": reflection.get("strategy"),
        }

    def _activity_reasoning(self) -> list[dict]:
        reasoning = []
        for reflection in self.memory.recent_reflections(8):
            stats = reflection.get("context_stats") or {}
            reasoning.append(
                {
                    "turn": int(reflection.get("turn") or 0),
                    "t": round(float(reflection.get("created") or 0.0), 3),
                    "summary": _clip_text(reflection.get("summary", ""), 600),
                    "diagnosis": _clip_text(reflection.get("diagnosis", ""), 400),
                    "next_test": _clip_text(reflection.get("next_test", ""), 400),
                    "memory_updates": int(stats.get("memory_updates", 0)),
                    "strategy_updated": bool(reflection.get("strategy_updated")),
                    "model_turns": max(1, min(8, int(reflection.get("model_turns") or 1))),
                    "duration_seconds": round(
                        max(0.0, float(reflection.get("duration_seconds") or 0.0)), 3
                    ),
                }
            )
        return reasoning

    def _set_activity(self, phase: str, *, decision: AgentDecision | None = None) -> None:
        self.client.agent_status = build_activity(
            self.client,
            goal=self.memory.goal,
            turn=self.memory.turn,
            strategy=self.memory.strategy,
            phase=phase,
            last_report=self.last_report,
            decision=decision,
            policy_source=self._last_policy_source,
            reasoning=self._activity_reasoning(),
        )

    def _journal_work_plan(self, plan: dict, *, source: str, turn: int) -> None:
        focus = _work_plan_focus(plan) or {}
        self.client.journal.record(
            "work_plan_updated",
            turn=turn,
            source=source,
            phase=focus.get("phase"),
            objective=focus.get("objective"),
            current_step=focus.get("current_step"),
            step_text=focus.get("step_text"),
            step_statuses=focus.get("step_statuses") or [],
        )

    def _complete_current_work_step(
        self, turn: int, *, quest_id: object = None, accepted: bool = False
    ) -> None:
        plan = self.memory.work_plan
        if not plan or plan.get("phase") not in ("quest", "turn_in"):
            if accepted and isinstance(plan, dict):
                self.memory.clear_work_plan()
                self.client.journal.record(
                    "plan_cleared_after_accept",
                    turn=turn,
                    quest_id=quest_id,
                    previous_phase=plan.get("phase"),
                )
            return
        steps = copy.deepcopy(plan.get("steps") or [])
        if not steps:
            self.memory.clear_work_plan()
            return
        current = int(plan.get("current_step") or 0)
        for index in range(min(max(current, 0), len(steps))):
            steps[index]["status"] = "done"
        if 0 <= current < len(steps):
            steps[current]["status"] = "done"
        if accepted:
            step_keywords = {"accept", "talk", "speak", "observe", "locate"}
            new_objective_markers = (
                "travel",
                "go to",
                "head to",
                "kill",
                "collect",
                "grind",
                "hunt",
                "fight",
                "explore",
                "complete",
                "turn in",
                "reward",
                "choose",
            )
        else:
            step_keywords = {"turn in", "complete", "reward", "choose", "observe", "talk"}
            new_objective_markers = (
                "travel",
                "go to",
                "head to",
                "accept",
                "kill",
                "collect",
                "grind",
                "hunt",
                "fight",
                "explore",
            )
        if not accepted and isinstance(quest_id, int):
            info = self.client.quests.get(quest_id)
            if isinstance(info, dict):
                for name in quest_target_summary(info).get("speak_with") or []:
                    if name:
                        step_keywords.add(str(name).casefold())
                title = str(info.get("title") or "").casefold()
                if title:
                    step_keywords.add(title)
        for index in range(current + 1, len(steps)):
            text = str(steps[index].get("text") or "").casefold()
            if any(marker in text for marker in new_objective_markers):
                break
            if any(keyword in text for keyword in step_keywords):
                steps[index]["status"] = "done"
            else:
                break
        next_step = next(
            (
                index
                for index in range(len(steps))
                if steps[index].get("status") != "done"
            ),
            None,
        )
        if next_step is None:
            self.memory.clear_work_plan()
            return
        saved = self.memory.save_work_plan(
            {**plan, "steps": steps, "current_step": next_step}
        )
        self._journal_work_plan(saved, source="host", turn=turn)

    @staticmethod
    def _event_position(event: dict) -> dict | None:
        position = event.get("position")
        if not isinstance(position, dict) or not all(
            isinstance(position.get(axis), (int, float)) for axis in ("x", "y", "z")
        ):
            return None
        return {
            "x": round(float(position["x"]), 2),
            "y": round(float(position["y"]), 2),
            "z": round(float(position["z"]), 2),
        }

    def _remember_journal_locations(self) -> None:
        need_initial = self.memory.initial_position is None
        remembered_giver = self.memory.last_quest_giver
        need_giver = remembered_giver is None or "available" not in remembered_giver
        if not (need_initial or need_giver):
            return
        initial = None
        path = self.client.journal.path
        if path is not None and path.exists():
            try:
                events = Journal.load(path)
            except (OSError, ValueError):
                events = []
            current_map = None
            names = {}
            available = set()
            giver_positions = {}
            for event in events:
                kind = event.get("kind")
                if kind == "entered_world":
                    current_map = event.get("map")
                    position = self._event_position(event)
                    if need_initial and initial is None and position is not None:
                        initial = {"map": current_map, **position}
                elif kind == "identified":
                    guid = _guid_key(event.get("guid", ""))
                    if guid and isinstance(event.get("name"), str):
                        names[guid] = event["name"]
                elif kind == "questgiver_status" and event.get("status") == "available":
                    available.add(_guid_key(event.get("guid", "")))
                elif kind in ("appeared", "disappeared"):
                    guid = _guid_key(event.get("guid", ""))
                    position = self._event_position(event)
                    if guid and position is not None and current_map is not None:
                        giver_positions[guid] = {
                            "map": current_map,
                            "name": event.get("name") or names.get(guid, ""),
                            **position,
                            "_t": float(event.get("t") or 0.0),
                        }
            if need_giver and giver_positions:
                for guid, giver in giver_positions.items():
                    if not giver.get("name"):
                        giver["name"] = names.get(guid, "")
                available_positions = [
                    {**giver, "available": True}
                    for guid, giver in giver_positions.items()
                    if guid in available
                ]
                candidates = available_positions or [
                    {**giver, "available": False} for giver in giver_positions.values()
                ]
                best = max(candidates, key=lambda giver: giver["_t"])
                best.pop("_t", None)
                self.memory.remember_quest_giver(best)
        if need_initial and initial is None and self.client.position is not None:
            initial = {
                "map": self.client.map_id,
                "x": round(self.client.position.x, 2),
                "y": round(self.client.position.y, 2),
                "z": round(self.client.position.z, 2),
            }
        if initial is not None:
            self.memory.remember_initial_position(initial)

    def _remember_visible_quest_giver(self, quest_givers: list[dict]) -> None:
        if not quest_givers:
            return
        available = [
            giver for giver in quest_givers if giver.get("quest_marker") == "yellow_exclamation"
        ]
        if not available and (self.memory.last_quest_giver or {}).get("available") is True:
            return
        candidates = (
            available
            or [giver for giver in quest_givers if giver.get("quest_status") not in (None, "none")]
            or quest_givers
        )
        for giver in candidates:
            position = giver.get("position")
            if isinstance(position, dict) and all(
                isinstance(position.get(axis), (int, float)) for axis in ("x", "y", "z")
            ):
                self.memory.remember_quest_giver(
                    {
                        "map": self.client.map_id,
                        "name": giver.get("name", ""),
                        "x": round(float(position["x"]), 2),
                        "y": round(float(position["y"]), 2),
                        "z": round(float(position["z"]), 2),
                        "available": giver in available,
                    }
                )
                return

    async def _refresh_visibility_if_needed(self) -> bool:
        """Relog at a remembered hub when stale visibility hides its quest giver."""
        if (
            self.client.conn is None
            or self.client.closed.is_set()
            or self.client.dead
            or self.client.guid is None
            or self.client.position is None
            or time.monotonic() < self._visibility_refresh_ready_at
        ):
            return False
        giver = self.memory.last_quest_giver
        if (
            not isinstance(giver, dict)
            or giver.get("available") is not True
            or giver.get("map") != self.client.map_id
        ):
            return False
        try:
            target = (float(giver["x"]), float(giver["y"]), float(giver["z"]))
        except (KeyError, TypeError, ValueError):
            return False
        here = (self.client.position.x, self.client.position.y, self.client.position.z)
        if math.dist(here, target) > self.limits.visibility_refresh_radius_yards:
            return False
        if self.client.quest_log:
            return False
        if any(unit.get("quest_marker") == "yellow_exclamation" for unit in self.client.nearby(40)):
            return False
        episodes = self.memory.recent_episodes(self.limits.visibility_refresh_no_progress_runs)
        if len(episodes) < self.limits.visibility_refresh_no_progress_runs or any(
            _episode_progress_changed(episode) is not False for episode in episodes
        ):
            return False
        self.client.journal.record(
            "visibility_refresh", reason="remembered available quest giver is not visible"
        )
        try:
            await self.client.reconnect()
        except ClientError as exc:
            self._visibility_refresh_ready_at = (
                time.monotonic() + self.limits.visibility_refresh_cooldown
            )
            self.client.journal.record("visibility_refresh_failed", error=str(exc))
            return False
        self._visibility_refresh_ready_at = (
            time.monotonic() + self.limits.visibility_refresh_cooldown
        )
        return True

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
            "alive",
            "lootable",
            "recent_attacker",
            "is_vendor",
            "can_repair",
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
                    "is_vendor",
                    "can_repair",
                )
                if key in unit
            }
            for unit in nearby
            if is_quest_giver_candidate(unit)
        ]
        visible_vendors = [
            {
                key: unit[key]
                for key in (
                    "guid",
                    "entry",
                    "name",
                    "position",
                    "distance",
                    "is_vendor",
                    "can_repair",
                )
                if key in unit
            }
            for unit in nearby_all
            if unit.get("is_vendor") is True
        ][:8]
        visible_repairers = [
            {
                key: unit[key]
                for key in (
                    "guid",
                    "entry",
                    "name",
                    "position",
                    "distance",
                    "can_repair",
                )
                if key in unit
            }
            for unit in nearby_all
            if unit.get("can_repair") is True
        ][:8]
        self._remember_visible_quest_giver(quest_givers)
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
        # quest_info may have arrived above. Recompute once its objective counters
        # are available so a reconnect cannot expose a stale complete=false flag to
        # this turn while the next turn sees the completion.
        quest_log = self.api.quest_log
        full_quests = self.api.quests
        for quest_id, quest in quests.items():
            status = quest_log.get(quest_id)
            info = full_quests.get(quest_id)
            if isinstance(status, dict) and isinstance(info, dict):
                progress = _objective_progress(status, info, self.client)
                if progress:
                    quest["objective_progress"] = progress
        quest_log_entries = _full_quest_log_entries(
            quest_log, full_quests, self.client
        )
        self._capture_live_quest_knowledge(all_quests)
        mails = sorted(
            self.api.mails.values(),
            key=lambda letter: letter.get("t", 0) if isinstance(letter, dict) else 0,
        )[-5:]
        spatial = self.api.spatial
        spatial_memory = getattr(self.api, "_spatial", None)
        if (
            spatial_memory is not None
            and self.client.map_id is not None
            and self.client.position is not None
        ):
            creature_sightings = spatial_memory.sightings(
                self.client.map_id,
                self.client.position,
                type="creature",
                limit=4096,
            )
        else:
            creature_sightings = self.api.sightings(type="creature", limit=64)
        self._current_creature_sighting_groups = _summarize_creature_sightings(
            creature_sightings, limit=128
        )
        spatial["recent_creature_sightings"] = self._current_creature_sighting_groups[:16]
        return {
            "me": me,
            "spatial": spatial,
            "nearby": nearby,
            "visible_quest_givers": quest_givers,
            "visible_vendors": visible_vendors,
            "visible_repairers": visible_repairers,
            "current_quest_offers": current_offers,
            "quests": quests,
            "quest_targets": quest_targets,
            "quest_log": quest_log,
            "quest_log_entries": quest_log_entries,
            "inventory": self.api.inventory,
            "party": self.api.party,
            "raid_targets": self.api.raid_targets,
            "dialog": compact_dialog(dialog),
            "mails": mails,
            "inventory_details": self.api.inventory_details,
            "recent_attackers": self._recent_attacker_observations(),
        }

    async def _context(self) -> tuple[dict, float, float, dict]:
        client_state = await self._client_state()
        self._remember_journal_locations()
        active_quests = active_quest_summaries(client_state)
        (
            wrong_turn_in_npc,
            expected_turn_in_npcs,
            turn_in_guidance_reset,
        ) = self._reconcile_wrong_turn_in_guidance(active_quests)
        active_quest_plan_reset = self._reconcile_active_quest_priority(active_quests)
        accepted_quest_plan_review = self._reconcile_accepted_quest_plan(active_quests)
        self._reconcile_recovery_plan(active_quests)
        inventory_plan_review = self._reconcile_satisfied_inventory_plan(client_state)
        spatial = client_state["spatial"]
        spatial["discovered_areas"] = discovery_names(
            self.client.map_id,
            spatial["explored_area_flags"],
            data_dir=self.client.settings.data_dir,
        )
        quest_sightings = {}
        for quest in active_quests:
            entries = [target["creature_id"] for target in quest["kill_targets"]]
            names = quest["speak_with"]
            sightings = []
            if entries and not quest["complete"]:
                sightings.extend(self.api.sightings(entry=entries, limit=3))
            if names and (quest["complete"] or _quest_npc_is_current_goal(quest)):
                sightings.extend(self.api.sightings(name=names, limit=2))
            if sightings:
                quest_sightings[quest["quest_id"]] = sightings
        spatial["quest_sightings"] = quest_sightings
        until = time.time()
        since = self.memory.journal_cursor or 0.0
        events = self.api.journal(since=since, until=until)
        summary = summarize_events(events, limit=self.limits.context_notable_events)
        failed = summary.get("failed_observations") or []
        if len(failed) > 4:
            summary["omitted_failed_observations"] = len(failed) - 4
        summary["failed_observations"] = [
            _compact_event(event) for event in failed[-4:]
        ]
        if wrong_turn_in_npc:
            summary["notable_events"] = [
                event
                for event in summary.get("notable_events") or []
                if not self._text_mentions_npc(
                    json.dumps(event, ensure_ascii=False, default=str), wrong_turn_in_npc
                )
            ]
        if active_quests:
            summary["notable_events"] = [
                event
                for event in summary.get("notable_events") or []
                if not self._is_generic_quest_search(event)
            ]
            summary["failed_observations"] = [
                event
                for event in summary.get("failed_observations") or []
                if not self._text_mentions_npc(
                    json.dumps(event, ensure_ascii=False, default=str), wrong_turn_in_npc
                )
            ]
        late_progress = _event_progress_changes(events)
        if late_progress:
            self.memory.augment_latest_episode_progress(late_progress)
        episode_history = self.memory.recent_episodes(
            max(
                1,
                self.limits.episode_context,
                self.limits.objective_stall_runs,
                DEATH_LOOP_HISTORY_EPISODES,
            )
        )
        last_episode = episode_history[-1] if episode_history else None
        recent_episodes = [
            {
                "turn": episode["turn"],
                "intent": _clip_text(episode.get("intent", ""), 200),
                "observation": _compact_episode_observation(episode.get("summary")),
                "report": compact_policy_report(
                    episode.get("report"),
                    result_chars=300,
                    error_chars=400,
                    max_failures=2,
                    max_logs=1,
                ),
            }
            for episode in episode_history[-self.limits.episode_context :]
        ]
        if wrong_turn_in_npc:
            for episode in recent_episodes:
                if self._text_mentions_npc(episode.get("intent"), wrong_turn_in_npc):
                    episode["intent"] = "[wrong turn-in NPC guidance omitted]"
                    episode["turn_in_npc_guidance_omitted"] = True
        if active_quests:
            for episode in recent_episodes:
                if self._is_generic_quest_search(episode.get("intent")):
                    episode["intent"] = "[superseded by active quest]"
                    episode["superseded_by_active_quest"] = True
        death_events = self._recent_death_history()
        stuck = analyze_stuck_episodes(
            episode_history,
            no_progress_runs=self.limits.stuck_no_progress_runs,
            repeated_policy_runs=self.limits.stuck_repeated_policy_runs,
            objective_stall_runs=self.limits.objective_stall_runs,
            fallback_intent=self.memory.strategy.get("intent", ""),
            active_objective=bool(active_quests),
            death_events=death_events,
            death_loop_runs=self.limits.death_loop_runs,
        )
        if wrong_turn_in_npc and self._text_mentions_npc(
            stuck.get("last_intent"), wrong_turn_in_npc
        ):
            stuck["last_intent"] = "[wrong turn-in NPC guidance omitted]"
        if active_quests and self._is_generic_quest_search(stuck.get("last_intent")):
            stuck["last_intent"] = "[superseded by active quest]"
        reflection_context = self._recent_reflection_context()
        if (
            wrong_turn_in_npc
            and isinstance(reflection_context, dict)
            and self._text_mentions_npc(json.dumps(reflection_context), wrong_turn_in_npc)
        ):
            reflection_context = {
                "turn": reflection_context.get("turn"),
                "turns_ago": reflection_context.get("turns_ago"),
                "summary": (
                    "[previous reflection referenced the wrong turn-in NPC and was "
                    "superseded by live quest text]"
                ),
                "stale_for_active_quest": True,
            }
        if (
            active_quests
            and isinstance(reflection_context, dict)
            and self._is_generic_quest_search(reflection_context)
        ):
            reflection_context = {
                "turn": reflection_context.get("turn"),
                "turns_ago": reflection_context.get("turns_ago"),
                "summary": (
                    "[previous reflection searched for a new quest giver before the active "
                    "quest was accepted]"
                ),
                "stale_for_active_quest": True,
            }
        completed_terms, active_terms = self._quest_target_terms(active_quests)
        summary["notable_events"] = self._filter_stale_event_summaries(
            summary.get("notable_events") or [], completed_terms, active_terms
        )
        reflection_text = " ".join(
            str(reflection_context.get(key) or "")
            for key in ("summary", "diagnosis", "next_test")
        ) if isinstance(reflection_context, dict) else ""
        memories, long_term_memories, raw_skills, stale_review = (
            self._reconcile_stale_quest_guidance(
                active_quests,
                completed_terms,
                active_terms,
                turn=self.memory.turn + 1,
                memories=self.memory.recent_memories(self.limits.memory_context * 5),
                long_term_memories=self.memory.long_term_memories(
                    self.limits.long_term_memory_context * 5
                ),
                skills=self.memory.list_skills(
                    self.limits.skill_context * 2, include_source=True
                ),
                reflection_text=reflection_text,
            )
        )
        npc_review = self._reconcile_completed_npc_guidance(
            active_quests, turn=self.memory.turn + 1
        )
        if npc_review:
            stale_review = {**(stale_review or {}), **npc_review}
        if inventory_plan_review:
            stale_review = {**(stale_review or {}), **inventory_plan_review}
        if wrong_turn_in_npc:
            memories = [
                item
                for item in memories
                if not self._text_mentions_npc(item.get("text"), wrong_turn_in_npc)
            ]
            long_term_memories = [
                item
                for item in long_term_memories
                if not self._text_mentions_npc(item.get("text"), wrong_turn_in_npc)
            ]
            raw_skills = [
                item
                for item in raw_skills
                if not self._text_mentions_npc(
                    f"{item.get('description') or ''} {item.get('source') or ''}",
                    wrong_turn_in_npc,
                )
            ]
        if stale_review.get("latest_reflection_references_completed_targets") and isinstance(
            reflection_context, dict
        ):
            reflection_context = {
                "turn": reflection_context.get("turn"),
                "turns_ago": reflection_context.get("turns_ago"),
                "summary": (
                    "[previous reflection referenced completed quest targets and was "
                    "superseded by the active quest]"
                ),
                "stale_for_active_quest": True,
            }
        if completed_terms:
            for episode in recent_episodes:
                if self._stale_text_only(
                    str(episode.get("intent") or ""), completed_terms, active_terms
                ):
                    episode["intent"] = "[completed-quest target intent omitted]"
                    episode["stale_for_active_quest"] = True
            if self._stale_text_only(
                str(stuck.get("last_intent") or ""), completed_terms, active_terms
            ):
                stuck["last_intent"] = "[completed-quest target intent omitted]"
        memories = _bounded_memory_context(
            memories,
            limit=self.limits.memory_context,
            chars=self.limits.memory_chars,
        )
        long_term_memories = _bounded_memory_context(
            long_term_memories,
            limit=self.limits.long_term_memory_context,
            chars=self.limits.long_term_memory_chars,
        )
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
            for skill in raw_skills[: self.limits.skill_context]
        ]
        skills = [skill for skill in skills if skill.get("last_reason") != "invalid_source"]
        model_error = self.memory.last_model_error or ""
        if model_error.startswith(
            (
                "You are alive and within 10 yards of available quest giver",
                "active quest priority rejected this policy",
                "stuck_analysis rejected a repeated policy",
                "This policy already opened the reward dialog.",
            )
        ) or (model_error.startswith("Quest [") and "is complete. Turn it in to" in model_error):
            model_error = ""
        quest_details = _active_quest_details(client_state, active_quests)
        full_map_view = build_map_view(
            client_state, data_dir=self.client.settings.data_dir
        )
        blocked_explore_headings = _recent_blocked_explore_headings(
            self.last_report, episode_history
        )
        situation = summarize_situation(
            client_state,
            active_quests,
            quest_details,
            full_map_view,
            episode_history,
            all_creature_sightings=self._current_creature_sighting_groups,
        )
        explored_headings = _recent_explore_headings(episode_history)
        if explored_headings:
            situation["recent_explore_headings"] = explored_headings
        if blocked_explore_headings:
            situation["blocked_explore_headings"] = blocked_explore_headings
        related_area = self._related_area_sightings(active_quests)
        if related_area:
            for quest_summary in situation.get("active_quests") or []:
                anchors = related_area.get(quest_summary.get("quest_id"))
                if anchors:
                    quest_summary["related_area_sightings"] = anchors
        map_view = _compact_model_map_view(full_map_view)
        last_policy_info = None
        last_result_value = None
        if last_episode is not None:
            last_result_value = last_episode["report"].get("result")
            if isinstance(last_result_value, str):
                try:
                    last_result_value = json.loads(last_result_value)
                except json.JSONDecodeError:
                    last_result_value = {}
        last_result_code = (
            str(last_result_value.get("result") or "").lower()
            if isinstance(last_result_value, dict)
            else ""
        )
        if last_episode is not None:
            execution = last_episode["report"].get("execution") or {}
            source = str(last_episode.get("policy") or "")
            last_policy_info = {
                "turn": last_episode["turn"],
                "intent": _clip_text(last_episode["intent"], 200),
                "source_available": bool(source),
                "saved_skill": execution.get("saved_skill"),
                "used_skill": execution.get("skill"),
            }
            if source and last_result_code != "rewarded" and (
                stuck.get("stuck")
                or stuck.get("objective_stalled")
                or "edit's old text" in model_error
                or "revise_policy" in model_error
            ):
                if "revise_policy" in model_error and "edit's old text" not in model_error:
                    last_policy_info["source_omitted"] = (
                        "previous revise_policy failed; write a fresh run_policy instead of "
                        "re-editing the old source (inspect_policy is available if exact source "
                        "is required)"
                    )
                elif (
                    isinstance(self.last_report, dict)
                    and self.last_report.get("reason") == "error"
                ):
                    last_policy_info["source_omitted"] = (
                        "the previous policy raised a runtime error; write a fresh corrected "
                        "run_policy (use inspect_policy only if you need the exact old source)"
                    )
                elif stuck.get("repeated_policy"):
                    last_policy_info["source_omitted"] = (
                        "repeated policy without observed progress; write a fresh policy"
                    )
                else:
                    last_policy_info["source"] = _clip_text(
                        source, self.limits.last_policy_context_chars
                    )
                    last_policy_info["source_truncated"] = (
                        len(source) > self.limits.last_policy_context_chars
                    )
            if last_result_code == "rewarded":
                last_policy_info["intent"] = "[quest rewarded; previous turn-in completed]"
                last_policy_info["source_omitted"] = (
                    "previous policy completed a quest; reassess before acting"
                )
                if recent_episodes:
                    recent_episodes[-1]["intent"] = (
                        "[quest rewarded; previous turn-in completed]"
                    )
        if last_policy_info is not None and completed_terms:
            if self._stale_text_only(
                str(last_policy_info.get("intent") or ""), completed_terms, active_terms
            ):
                last_policy_info["intent"] = "[completed-quest target intent omitted]"
                last_policy_info["stale_for_active_quest"] = True
            if "source" in last_policy_info and self._stale_text_only(
                str(last_policy_info.get("source") or ""), completed_terms, active_terms
            ):
                last_policy_info.pop("source", None)
                last_policy_info.pop("source_truncated", None)
                last_policy_info["source_omitted"] = "referenced completed quest targets"
        if last_policy_info is not None and wrong_turn_in_npc:
            if self._text_mentions_npc(last_policy_info.get("intent"), wrong_turn_in_npc):
                last_policy_info["intent"] = "[wrong turn-in NPC guidance omitted]"
                last_policy_info["turn_in_npc_guidance_omitted"] = True
            if "source" in last_policy_info and self._text_mentions_npc(
                last_policy_info.get("source"), wrong_turn_in_npc
            ):
                last_policy_info.pop("source", None)
                last_policy_info.pop("source_truncated", None)
                last_policy_info["source_omitted"] = "referenced the wrong turn-in NPC"
        if last_policy_info is not None and active_quests:
            if self._is_generic_quest_search(last_policy_info.get("intent")):
                last_policy_info["intent"] = "[superseded by active quest]"
                last_policy_info["superseded_by_active_quest"] = True
            if "source" in last_policy_info and self._is_generic_quest_search(
                last_policy_info.get("source")
            ):
                last_policy_info.pop("source", None)
                last_policy_info.pop("source_truncated", None)
                last_policy_info["source_omitted"] = "superseded by active quest"
        blocked_turn_in_names = self._blocked_turn_in_names(active_quests)
        if blocked_turn_in_names:
            for episode in recent_episodes:
                if self._is_turn_in_npc_action(
                    episode.get("intent"), blocked_turn_in_names
                ):
                    episode["intent"] = "[turn-in NPC is not the current objective]"
                    episode["turn_in_npc_not_current"] = True
            if self._is_turn_in_npc_action(stuck.get("last_intent"), blocked_turn_in_names):
                stuck["last_intent"] = "[turn-in NPC is not the current objective]"
            if self._is_turn_in_npc_action(reflection_context, blocked_turn_in_names):
                reflection_context = {
                    "turn": reflection_context.get("turn"),
                    "turns_ago": reflection_context.get("turns_ago"),
                    "summary": "[previous reflection aimed at a turn-in NPC too early]",
                    "stale_for_active_quest": True,
                }
            if last_policy_info is not None:
                if self._is_turn_in_npc_action(
                    last_policy_info.get("intent"), blocked_turn_in_names
                ):
                    last_policy_info["intent"] = "[turn-in NPC is not the current objective]"
                source = str(last_policy_info.get("source") or "").casefold()
                if source and any(name in source for name in blocked_turn_in_names):
                    last_policy_info.pop("source", None)
                    last_policy_info.pop("source_truncated", None)
                    last_policy_info["source_omitted"] = (
                        "targeted a turn-in NPC before the objective was complete"
                    )
        death_avoid_positions = (
            _death_hazard_clusters(
                death_events,
                map_id=self.client.map_id,
                base_radius_yards=self.limits.death_hazard_radius_yards,
            )
            if stuck.get("death_loop") and not self.client.dead
            else []
        )
        unsafe_recent_death_targets = _strip_death_area_situation_targets(
            situation,
            death_avoid_positions,
            radius_yards=self.limits.death_hazard_radius_yards,
        )
        self._apply_observed_quest_match_override(
            situation,
            stale_review=stale_review,
            recent_episodes=recent_episodes,
            stuck=stuck,
            reflection_context=reflection_context,
            memories=memories,
            long_term_memories=long_term_memories,
            last_policy=last_policy_info,
        )
        quest_log_entries = client_state.pop("quest_log_entries", [])
        context = {
            "goal": self.goal,
            "turn": self.memory.turn + 1,
            "character": self.client.character.name if self.client.character is not None else None,
            "situation": situation,
            "last_reflection": reflection_context,
            "active_quests": active_quests,
            "quest_log_entries": quest_log_entries,
            "strategy": self.memory.strategy,
            "work_plan": self.memory.work_plan,
            "map_view": map_view,
            "initial_position": self.memory.initial_position,
            "last_quest_giver": self.memory.last_quest_giver,
            "memories": memories,
            "long_term_memories": long_term_memories,
            "skills": skills,
            "recent_episodes": recent_episodes,
            "stuck_analysis": stuck,
            "observations": {"since": since, "until": until, "summary": summary},
            "client_state": client_state,
            "last_policy": last_policy_info,
            "last_policy_report": compact_policy_report(self.last_report),
            "previous_model_error": _clip_text(model_error, 600) or None,
        }
        if unsafe_recent_death_targets:
            context["unsafe_recent_death_targets"] = unsafe_recent_death_targets[:4]
        if stale_review:
            context["stale_state_review"] = stale_review
        if turn_in_guidance_reset:
            context["turn_in_guidance_reset"] = {
                "reason": "previous guidance named an NPC that could not authorize the reward",
                "correct_turn_in_npcs": expected_turn_in_npcs[:3],
            }
        if active_quest_plan_reset:
            context["active_quest_plan_reset"] = {
                "reason": "a generic new-quest search plan was superseded by an active quest",
                "active_quest_ids": [
                    quest.get("quest_id")
                    for quest in active_quests[:3]
                    if isinstance(quest, dict) and quest.get("quest_id") is not None
                ],
            }
        if accepted_quest_plan_review:
            context["accepted_quest_plan_reset"] = accepted_quest_plan_review
        return context, since, until, summary

    async def _long_term_context(
        self,
    ) -> tuple[dict, float, float, dict, list[dict], dict]:
        """Build a bounded, long-horizon view for periodic reflection."""
        client_state = await self._client_state()
        self._remember_journal_locations()
        active_quests = active_quest_summaries(client_state)
        (
            wrong_turn_in_npc,
            expected_turn_in_npcs,
            turn_in_guidance_reset,
        ) = self._reconcile_wrong_turn_in_guidance(active_quests)
        active_quest_plan_reset = self._reconcile_active_quest_priority(active_quests)
        accepted_quest_plan_review = self._reconcile_accepted_quest_plan(active_quests)
        self._reconcile_recovery_plan(active_quests)
        inventory_plan_review = self._reconcile_satisfied_inventory_plan(client_state)
        spatial = client_state["spatial"]
        spatial["discovered_areas"] = discovery_names(
            self.client.map_id,
            spatial["explored_area_flags"],
            data_dir=self.client.settings.data_dir,
        )
        quest_sightings = {}
        for quest in active_quests:
            entries = [target["creature_id"] for target in quest["kill_targets"]]
            names = quest["speak_with"]
            sightings = []
            if entries and not quest["complete"]:
                sightings.extend(self.api.sightings(entry=entries, limit=3))
            if names and (quest["complete"] or _quest_npc_is_current_goal(quest)):
                sightings.extend(self.api.sightings(name=names, limit=2))
            if sightings:
                quest_sightings[quest["quest_id"]] = sightings
        spatial["quest_sightings"] = quest_sightings

        until = time.time()
        lookback = max(0.0, float(self.limits.long_term_reasoning_journal_lookback))
        since = max(0.0, until - lookback)
        events = self.api.journal(since=since, until=until)
        route = _recent_route_points(events, self.client.map_id)
        journal_history = summarize_events(
            events,
            limit=max(0, self.limits.long_term_reasoning_journal_events),
        )
        say_limit = max(0, self.limits.long_term_reasoning_journal_say)
        if len(journal_history["say"]) > say_limit:
            omitted_say = len(journal_history["say"]) - say_limit
            journal_history["say"] = journal_history["say"][-say_limit:] if say_limit else []
            journal_history["omitted_say_messages"] = omitted_say
        failed = journal_history.get("failed_observations") or []
        failed_limit = max(0, self.limits.long_term_reasoning_failed_observations)
        compact_failed = (
            [_compact_event(event) for event in failed[-failed_limit:]] if failed_limit else []
        )
        if len(failed) > len(compact_failed):
            journal_history["omitted_failed_observations"] = len(failed) - len(compact_failed)
        journal_history["failed_observations"] = compact_failed
        if wrong_turn_in_npc:
            journal_history["notable_events"] = [
                event
                for event in journal_history.get("notable_events") or []
                if not self._text_mentions_npc(
                    json.dumps(event, ensure_ascii=False, default=str), wrong_turn_in_npc
                )
            ]
        if active_quests:
            journal_history["notable_events"] = [
                event
                for event in journal_history.get("notable_events") or []
                if not self._is_generic_quest_search(event)
            ]
            journal_history["failed_observations"] = [
                event
                for event in journal_history.get("failed_observations") or []
                if not self._text_mentions_npc(
                    json.dumps(event, ensure_ascii=False, default=str), wrong_turn_in_npc
                )
            ]

        analysis_episodes = self.memory.recent_episodes(
            max(
                1,
                self.limits.long_term_reasoning_episodes,
                DEATH_LOOP_HISTORY_EPISODES,
            )
        )
        raw_episodes = analysis_episodes[
            -max(1, self.limits.long_term_reasoning_episodes) :
        ]
        policy_episode_start = max(
            0, len(raw_episodes) - max(0, self.limits.long_term_reasoning_policy_episodes)
        )
        episode_history = []
        for index, episode in enumerate(raw_episodes):
            item = {
                "turn": episode.get("turn"),
                "intent": _clip_text(episode.get("intent", ""), 160),
                "observation": _compact_episode_observation(episode.get("summary")),
                "report": compact_policy_report(
                    episode.get("report"),
                    result_chars=280,
                    error_chars=360,
                    max_failures=2,
                    max_logs=1,
                ),
            }
            source = str(episode.get("policy") or "")
            if index >= policy_episode_start and source:
                item["policy"] = _clip_text(
                    source, self.limits.long_term_reasoning_policy_chars
                )
                if len(source) > self.limits.long_term_reasoning_policy_chars:
                    item["policy_truncated"] = True
            episode_history.append(item)
        if wrong_turn_in_npc:
            for item in episode_history:
                if self._text_mentions_npc(item.get("intent"), wrong_turn_in_npc):
                    item["intent"] = "[wrong turn-in NPC guidance omitted]"
                    item["turn_in_npc_guidance_omitted"] = True
                if "policy" in item and self._text_mentions_npc(
                    item.get("policy"), wrong_turn_in_npc
                ):
                    item["policy"] = "[wrong turn-in NPC policy omitted]"
                    item["policy_omitted"] = True
                    item.pop("policy_truncated", None)
        if active_quests:
            for item in episode_history:
                if self._is_generic_quest_search(item.get("intent")):
                    item["intent"] = "[superseded by active quest]"
                    item["superseded_by_active_quest"] = True
                if "policy" in item and self._is_generic_quest_search(item.get("policy")):
                    item["policy"] = "[superseded by active quest]"
                    item["policy_omitted"] = True
                    item.pop("policy_truncated", None)
        blocked_turn_in_names = self._blocked_turn_in_names(active_quests)
        if blocked_turn_in_names:
            for item in episode_history:
                if self._is_turn_in_npc_action(item.get("intent"), blocked_turn_in_names):
                    item["intent"] = "[turn-in NPC is not the current objective]"
                    item["turn_in_npc_not_current"] = True
                policy_text = str(item.get("policy") or "").casefold()
                if policy_text and any(name in policy_text for name in blocked_turn_in_names):
                    item["policy"] = "[turn-in NPC policy omitted]"
                    item["policy_omitted"] = True
                    item.pop("policy_truncated", None)

        death_events = self._recent_death_history()
        stuck = analyze_stuck_episodes(
            analysis_episodes,
            no_progress_runs=self.limits.stuck_no_progress_runs,
            repeated_policy_runs=self.limits.stuck_repeated_policy_runs,
            objective_stall_runs=self.limits.objective_stall_runs,
            fallback_intent=self.memory.strategy.get("intent", ""),
            active_objective=bool(active_quests),
            death_events=death_events,
            death_loop_runs=self.limits.death_loop_runs,
        )
        if stuck.get("repeated_policy"):
            for item in episode_history:
                if "policy" in item:
                    item["policy"] = "[repeated policy source omitted]"
                    item["policy_omitted"] = True
                    item.pop("policy_truncated", None)
        if wrong_turn_in_npc and self._text_mentions_npc(
            stuck.get("last_intent"), wrong_turn_in_npc
        ):
            stuck["last_intent"] = "[wrong turn-in NPC guidance omitted]"
        if active_quests and self._is_generic_quest_search(stuck.get("last_intent")):
            stuck["last_intent"] = "[superseded by active quest]"
        if self._is_turn_in_npc_action(stuck.get("last_intent"), blocked_turn_in_names):
            stuck["last_intent"] = "[turn-in NPC is not the current objective]"
        completed_terms, active_terms = self._quest_target_terms(active_quests)
        journal_history["notable_events"] = self._filter_stale_event_summaries(
            journal_history.get("notable_events") or [], completed_terms, active_terms
        )
        previous_attempt = None
        prior_reflections = self.memory.recent_reflections(1)
        if prior_reflections:
            prior = prior_reflections[-1]
            prior_turn = int(prior.get("turn") or 0)
            episodes_since = [
                episode
                for episode in self.memory.recent_episodes(50)
                if int(episode.get("turn") or 0) > prior_turn
            ]
            progress_since = any(
                isinstance((episode.get("report") or {}).get("progress"), dict)
                and (episode.get("report") or {})
                .get("progress", {})
                .get("changed")
                is True
                for episode in episodes_since
            )

            def result_brief(episode: dict) -> str:
                result = (episode.get("report") or {}).get("result")
                if isinstance(result, dict):
                    code = result.get("result") or result.get("status") or result.get("kind") or ""
                    reason = result.get("reason") or result.get("detail") or ""
                    return _clip_text(" ".join(str(part) for part in (code, reason) if part), 120)
                return _clip_text(str(result or ""), 120)

            previous_attempt = {
                "turn": prior_turn,
                "next_test": _clip_text(prior.get("next_test", ""), 600),
                "episodes_since": len(episodes_since),
                "progress_since": progress_since,
                "intents_since": [
                    _clip_text(episode.get("intent", ""), 160)
                    for episode in episodes_since[-4:]
                ],
                "results_since": [result_brief(episode) for episode in episodes_since[-4:]],
            }
        if stuck.get("death_loop"):
            previous_attempt = {
                "superseded_by_death_loop": True,
                "note": (
                    "The previous plan repeatedly entered a recorded death area. Do not reuse "
                    "its next_test. Choose a different phase and a concrete action from current "
                    "observations, such as a visible quest giver, safer observed target, or "
                    "gear/spell preparation."
                ),
            }
            stale_death_markers = (
                "recent death area",
                "death loop",
                "repeated death",
                "avoid the recent death",
            )

            def without_stale_death_text(value: object) -> object:
                if isinstance(value, dict):
                    return {
                        key: without_stale_death_text(item)
                        for key, item in value.items()
                    }
                if isinstance(value, list):
                    return [without_stale_death_text(item) for item in value]
                if isinstance(value, str) and any(
                    marker in value.casefold() for marker in stale_death_markers
                ):
                    return "[superseded by the recent death loop]"
                return value

            for item in episode_history:
                item["intent"] = without_stale_death_text(item.get("intent"))
                if isinstance(item.get("intent"), str) and item["intent"].startswith(
                    "[superseded by"
                ):
                    item["superseded_by_death_loop"] = True
            reflection_work_plan = without_stale_death_text(self.memory.work_plan)
        else:
            reflection_work_plan = self.memory.work_plan
        reflection_text = str((previous_attempt or {}).get("next_test") or "")
        raw_memories = self.memory.recent_memories(
            self.limits.long_term_reasoning_memories * 5
        )
        raw_long_term_memories = self.memory.long_term_memories(
            self.limits.long_term_reasoning_long_term_memories * 5
        )
        raw_skills = self.memory.list_skills(
            self.limits.long_term_reasoning_skills * 2, include_source=True
        )
        (
            raw_memories,
            raw_long_term_memories,
            raw_skills,
            stale_review,
        ) = self._reconcile_stale_quest_guidance(
            active_quests,
            completed_terms,
            active_terms,
            turn=self.memory.turn + 1,
            memories=raw_memories,
            long_term_memories=raw_long_term_memories,
            skills=raw_skills,
            reflection_text=reflection_text,
        )
        npc_review = self._reconcile_completed_npc_guidance(
            active_quests, turn=self.memory.turn + 1
        )
        if npc_review:
            stale_review = {**(stale_review or {}), **npc_review}
        if inventory_plan_review:
            stale_review = {**(stale_review or {}), **inventory_plan_review}
        if wrong_turn_in_npc:
            raw_memories = [
                item
                for item in raw_memories
                if not self._text_mentions_npc(item.get("text"), wrong_turn_in_npc)
            ]
            raw_long_term_memories = [
                item
                for item in raw_long_term_memories
                if not self._text_mentions_npc(item.get("text"), wrong_turn_in_npc)
            ]
            raw_skills = [
                item
                for item in raw_skills
                if not self._text_mentions_npc(
                    f"{item.get('description') or ''} {item.get('source') or ''}",
                    wrong_turn_in_npc,
                )
            ]
            if previous_attempt:
                if self._text_mentions_npc(
                    previous_attempt.get("next_test"), wrong_turn_in_npc
                ):
                    previous_attempt["next_test"] = (
                        "[previous next_test referenced the wrong turn-in NPC]"
                    )
                    previous_attempt["turn_in_npc_guidance_omitted"] = True
                previous_attempt["intents_since"] = [
                    (
                        "[wrong turn-in NPC guidance omitted]"
                        if self._text_mentions_npc(intent, wrong_turn_in_npc)
                        else intent
                    )
                    for intent in (previous_attempt.get("intents_since") or [])
                ]
        if active_quests:
            raw_memories = [
                item
                for item in raw_memories
                if not self._is_generic_quest_search(item.get("text"))
            ]
            raw_long_term_memories = [
                item
                for item in raw_long_term_memories
                if not self._is_generic_quest_search(item.get("text"))
            ]
            raw_skills = [
                item
                for item in raw_skills
                if not self._is_generic_quest_search(
                    f"{item.get('description') or ''} {item.get('source') or ''}"
                )
            ]
            if previous_attempt:
                if self._is_generic_quest_search(previous_attempt.get("next_test")):
                    previous_attempt["next_test"] = (
                        "[previous next_test searched for a new quest giver before the active "
                        "quest was accepted]"
                    )
                    previous_attempt["superseded_by_active_quest"] = True
                previous_attempt["intents_since"] = [
                    (
                        "[superseded by active quest]"
                        if self._is_generic_quest_search(intent)
                        else intent
                    )
                    for intent in (previous_attempt.get("intents_since") or [])
                ]
        if previous_attempt and stale_review.get(
            "latest_reflection_references_completed_targets"
        ):
            previous_attempt = {**previous_attempt, "stale_for_active_quest": True}
        if completed_terms:
            for item in episode_history:
                if self._stale_text_only(
                    str(item.get("intent") or ""), completed_terms, active_terms
                ):
                    item["intent"] = "[completed-quest target intent omitted]"
                    item["stale_for_active_quest"] = True
                if "policy" in item and self._stale_text_only(
                    str(item.get("policy") or ""), completed_terms, active_terms
                ):
                    item["policy"] = "[completed-quest target policy omitted]"
                    item["policy_omitted"] = True
                    item.pop("policy_truncated", None)
            if self._stale_text_only(
                str(stuck.get("last_intent") or ""), completed_terms, active_terms
            ):
                stuck["last_intent"] = "[completed-quest target intent omitted]"
            if previous_attempt:
                if self._stale_text_only(
                    str(previous_attempt.get("next_test") or ""),
                    completed_terms,
                    active_terms,
                ):
                    previous_attempt["next_test"] = (
                        "[previous next_test referenced completed quest targets]"
                    )
                    previous_attempt["stale_for_active_quest"] = True
                previous_attempt["intents_since"] = [
                    (
                        "[completed-quest target intent omitted]"
                        if self._stale_text_only(str(intent), completed_terms, active_terms)
                        else intent
                    )
                    for intent in (previous_attempt.get("intents_since") or [])
                ]
        memories = _bounded_memory_context(
            raw_memories,
            limit=self.limits.long_term_reasoning_memories,
            chars=self.limits.long_term_reasoning_memory_chars,
        )
        long_term_memories = _bounded_memory_context(
            raw_long_term_memories,
            limit=self.limits.long_term_reasoning_long_term_memories,
            chars=self.limits.long_term_reasoning_memory_chars,
        )
        skills = [
            {
                "name": skill.get("name", ""),
                "description": _clip_text(
                    skill.get("description", ""), self.limits.skill_description_chars
                ),
                "parameters": skill.get("parameters", []),
                "successes": skill.get("successes", 0),
                "failures": skill.get("failures", 0),
                "last_reason": _clip_text(skill.get("last_reason") or "", 160),
            }
            for skill in raw_skills[: self.limits.long_term_reasoning_skills]
        ]
        skills = [skill for skill in skills if skill.get("last_reason") != "invalid_source"]
        map_view = build_map_view(
            client_state, route=route, data_dir=self.client.settings.data_dir
        )
        quest_details = _active_quest_details(client_state, active_quests)
        blocked_explore_headings = _recent_blocked_explore_headings(
            self.last_report, analysis_episodes
        )
        situation = summarize_situation(
            client_state,
            active_quests,
            quest_details,
            map_view,
            raw_episodes,
            all_creature_sightings=self._current_creature_sighting_groups,
        )
        explored_headings = _recent_explore_headings(raw_episodes)
        if explored_headings:
            situation["recent_explore_headings"] = explored_headings
        if blocked_explore_headings:
            situation["blocked_explore_headings"] = blocked_explore_headings
        related_area = self._related_area_sightings(active_quests)
        if related_area:
            for quest_summary in situation.get("active_quests") or []:
                anchors = related_area.get(quest_summary.get("quest_id"))
                if anchors:
                    quest_summary["related_area_sightings"] = anchors
        active_quest_ids = {
            int(quest["quest_id"])
            for quest in active_quests
            if isinstance(quest.get("quest_id"), int)
        }
        observed_feedback = diagnose_policy_report(
            self.last_report,
            active_quest_ids=active_quest_ids,
            active_quests=situation.get("active_quests") or active_quests,
        )
        compact_map_view = _compact_model_map_view(map_view)
        offered_ids = {
            str(quest_id) for quest_id in (client_state.get("current_quest_offers") or [])
        }
        offered_quest_details = {
            key: value for key, value in quest_details.items() if key in offered_ids
        }
        death_avoid_positions = (
            _death_hazard_clusters(
                death_events,
                map_id=self.client.map_id,
                base_radius_yards=self.limits.death_hazard_radius_yards,
            )
            if stuck.get("death_loop") and not self.client.dead
            else []
        )
        unsafe_recent_death_targets = _strip_death_area_situation_targets(
            situation,
            death_avoid_positions,
            radius_yards=self.limits.death_hazard_radius_yards,
        )
        self._apply_observed_quest_match_override(
            situation,
            stale_review=stale_review,
            recent_episodes=episode_history,
            stuck=stuck,
            memories=memories,
            long_term_memories=long_term_memories,
            previous_attempt=previous_attempt,
        )
        quest_log_entries = client_state.pop("quest_log_entries", [])
        context = {
            "mode": "long_term_reasoning",
            "reason": "periodic long-term reasoning; gameplay is paused",
            "goal": self.goal,
            "turn": self.memory.turn + 1,
            "character": self.client.character.name if self.client.character is not None else None,
            "situation": situation,
            "observed_feedback": observed_feedback,
            **({"previous_attempt": previous_attempt} if previous_attempt else {}),
            "current_state": _reflection_current_state(client_state),
            "quest_log_entries": quest_log_entries,
            "work_plan": reflection_work_plan,
            "map_view": compact_map_view,
            "stuck_analysis": stuck,
            "history_summary": summarize_episode_history(raw_episodes),
            "episode_history": episode_history,
            "memories": memories,
            "long_term_memories": long_term_memories,
            "skills": skills,
            "observations": {
                "since": since,
                "until": until,
                "summary": journal_history,
            },
            "initial_position": self.memory.initial_position,
            "last_quest_giver": self.memory.last_quest_giver,
            "previous_model_error": _clip_text(self.memory.last_model_error or "", 600) or None,
        }
        if unsafe_recent_death_targets:
            context["unsafe_recent_death_targets"] = unsafe_recent_death_targets[:4]
        if stuck.get("death_loop"):
            context["death_loop_replan_required"] = {
                "reason": (
                    "The previous plan text was superseded because it repeatedly entered a "
                    "recorded death area."
                ),
                "instruction": (
                    "Choose a different phase and a concrete safe action from current "
                    "observations. Do not reuse the previous next_test or the death-blocked "
                    "objective as the next_test. Prefer a visible quest giver, a safer observed "
                    "target, or gear/spell preparation, and write a new work_plan."
                ),
            }
        if stale_review:
            context["stale_state_review"] = stale_review
        if turn_in_guidance_reset:
            context["turn_in_guidance_reset"] = {
                "reason": "previous guidance named an NPC that could not authorize the reward",
                "correct_turn_in_npcs": expected_turn_in_npcs[:3],
            }
        if active_quest_plan_reset:
            context["active_quest_plan_reset"] = {
                "reason": "a generic new-quest search plan was superseded by an active quest",
                "active_quest_ids": [
                    quest.get("quest_id")
                    for quest in active_quests[:3]
                    if isinstance(quest, dict) and quest.get("quest_id") is not None
                ],
            }
        if accepted_quest_plan_review:
            context["accepted_quest_plan_reset"] = accepted_quest_plan_review
        brief = self._live_decision_brief(
            active_quests,
            situation,
            stale_review=stale_review,
            last_report=self.last_report,
            replan_reason=self._pending_replan,
            previous_error=self.memory.last_model_error or "",
            dialog=client_state.get("dialog"),
            work_plan_focus=_work_plan_focus(reflection_work_plan),
            last_reflection=previous_attempt,
            avoid_positions=death_avoid_positions,
            unsafe_recent_death_targets=unsafe_recent_death_targets,
        )
        self._reconcile_missing_waypoint_guidance(context, brief)
        if brief:
            context["decision_brief"] = brief
        if offered_quest_details:
            context["offered_quest_details"] = offered_quest_details
        stats = {
            "episodes": len(episode_history),
            "memories": len(memories),
            "long_term_memories": len(long_term_memories),
            "skills": len(skills),
            "journal_events": int(journal_history.get("event_count") or 0),
            "map_route_points": len(route),
        }
        stats["context_chars"] = len(json.dumps(context, ensure_ascii=False))
        stats["section_chars"] = {
            key: len(json.dumps(value, ensure_ascii=False))
            for key, value in context.items()
            if value not in (None, [], {}, "")
        }
        return context, since, until, stats, route, client_state

    def _model_content(
        self,
        context: dict,
        client_state: dict,
        *,
        minimap_note: str = "",
        map_route: list[dict] | None = None,
        overview_maps: bool = False,
    ) -> str | list[dict]:
        content = json.dumps(context, ensure_ascii=False)
        if not getattr(self.backend, "map_image", False):
            return content
        images = []
        data_dir = self.client.settings.data_dir
        if url := minimap_url(client_state, data_dir=data_dir):
            images.append(("minimap", url))
        if overview_maps:
            if url := zone_map_url(client_state, route=map_route, data_dir=data_dir):
                images.append(("zone_map", url))
            if url := world_map_url(client_state, route=map_route, data_dir=data_dir):
                images.append(("world_map", url))
        if images:
            if overview_maps:
                descriptions = {
                    "minimap": "north-up local minimap centered on the character",
                    "zone_map": "current zone map projected through its zone frame",
                    "world_map": (
                        "world map of both continents projected through the continent frame"
                    ),
                }
                labels = "; ".join(
                    f"{name} ({descriptions.get(name, 'map view')})"
                    for name, _url in images
                )
                note = (
                    minimap_note
                    or "The attached maps use only this client's observations and local map data. "
                )
                note += (
                    f" Attached map images, in order: {labels}. The zone and world maps mark the "
                    "character, recent visited route and quest sightings. Use them together with "
                    "map_view for exact coordinates."
                )
            else:
                note = minimap_note or (
                    "The image is north-up. Gold markers are numbered in "
                    "quest_sightings order. Green shading is game map discovery; blue "
                    "markers are places this character actually visited."
                )
            content = [
                {"type": "text", "text": content + "\n" + note}
            ] + [
                {"type": "image_url", "image_url": {"url": url}}
                for _name, url in images
            ]
        return content

    async def _long_term_reasoning_exchange(
        self,
    ) -> tuple[LongTermReflection, int, dict]:
        context, since, until, stats, map_route, client_state = await self._long_term_context()
        max_turns = max(1, int(self.limits.long_term_reasoning_max_turns))
        reflection_system = long_term_reasoning_prompt(max_turns=max_turns)
        prior_attempt = context.get("previous_attempt")
        prior_attempt = prior_attempt if isinstance(prior_attempt, dict) else {}
        stored_reflections = self.memory.recent_reflections(1)
        prior_next_test = (
            str(stored_reflections[-1].get("next_test", ""))
            if stored_reflections
            else ""
        )
        reflection_options = _reflection_rejection_options(context)
        options_text = (
            " Concrete client-observed options: " + "; ".join(reflection_options) + "."
            if reflection_options
            else ""
        )
        context["reflection_focus"] = (
            "Base the reflection on decision_brief, stale_state_review, situation, "
            "observed_feedback and current_state; treat episode_history, previous_attempt, "
            "work_plan and memories as past evidence, not a plan to copy. Use only the active "
            "quest objective text and remaining objective targets in decision_brief/current_state "
            "as current target truth; if older state names different creatures, rewrite the "
            "work_plan and next_test from the live quest text. Reconcile accepted quests with "
            "dialog offers, name the concrete client-grounded blocker, and set next_test to one "
            "observable change for the next normal turn. If local questing is complete or points "
            "to another settlement or road, test a map- and quest-text-grounded travel step. "
            "Never repeat the exact previous_attempt.next_test; restate the next test concretely "
            "for the current state. Save the reflection now if the context is sufficient."
            + options_text
        )
        max_context_chars = _prompt_context_char_budget(
            model_input_tokens=self.limits.model_input_tokens,
            base_system_chars=len(reflection_system),
        )
        model_context, prompt_compactions = _compact_prompt_context(
            context, max_context_chars
        )
        if prompt_compactions:
            self.client.journal.record(
                "model_context_compacted",
                mode="long_term_reasoning",
                trimmed=prompt_compactions,
                context_chars=len(json.dumps(model_context, ensure_ascii=False)),
                max_chars=max_context_chars,
            )
        reflection_content = self._model_content(
            model_context,
            model_context.get("client_state") or client_state,
            minimap_note="The attached maps use only this client's observations.",
            map_route=map_route,
            overview_maps=True,
        )
        reflection_prompt = reflection_system
        messages = [
            {
                "role": "system",
                "content": reflection_prompt,
            },
            {
                "role": "user",
                "content": reflection_content,
            },
        ]
        for model_turn in range(1, max_turns + 1):
            reply = await self._complete_with_death_watch(messages)
            if reply is None:
                raise _CharacterDiedDuringInference
            if reply.finish_reason == "length":
                raise DecisionError(
                    "long-term reasoning reply hit the output token limit. Return a shorter "
                    "JSON object with every bracket and quote closed."
                )
            try:
                parsed = parse_long_term_reflection(
                    reply.content,
                    max_memory_updates=self.limits.long_term_reasoning_memory_updates,
                    existing_work_plan=self.memory.work_plan,
                )
            except DecisionError as exc:
                raise DecisionError(
                    _clip_text(f"{exc}; raw reply: {reply.content}", 900)
                ) from exc
            if isinstance(parsed, LongTermReflection):
                if prior_next_test and _next_test_is_repeat(
                    prior_next_test,
                    parsed.next_test,
                    progress_since=bool(prior_attempt.get("progress_since")),
                ):
                    repaired_next_test = _reflection_repeat_repair(
                        context, prior_next_test, parsed.next_test
                    )
                    if repaired_next_test is not None:
                        original_next_test = parsed.next_test
                        repaired_strategy = {
                            "intent": (
                                "Talk to the nearby observed quest giver "
                                "and handle the dialog"
                            ),
                            "plan": [repaired_next_test],
                            "expectation": (
                                "The dialog shows quest offers or a fresh quest is accepted"
                            ),
                        }
                        base_plan = (
                            parsed.work_plan
                            if isinstance(parsed.work_plan, dict)
                            else self.memory.work_plan
                        )
                        repaired_work_plan = parsed.work_plan
                        if isinstance(base_plan, dict):
                            plan = copy.deepcopy(base_plan)
                            steps = plan.get("steps")
                            steps = steps if isinstance(steps, list) else []
                            current = plan.get("current_step")
                            current = current if type(current) is int else 0
                            done_when = (
                                "The observed quest dialog shows offers or a fresh quest "
                                "is accepted"
                            )
                            if 0 <= current < len(steps) and isinstance(steps[current], dict):
                                steps[current]["text"] = repaired_next_test
                                steps[current]["done_when"] = done_when
                                steps[current]["status"] = "pending"
                            else:
                                steps = [
                                    {
                                        "text": repaired_next_test,
                                        "done_when": done_when,
                                        "status": "pending",
                                    }
                                ]
                                current = 0
                            plan["steps"] = steps
                            plan["current_step"] = current
                            plan["objective"] = (
                                "Talk to the nearby observed quest giver and handle the dialog"
                            )
                            plan["done_when"] = done_when
                            repaired_work_plan = plan
                        parsed = replace(
                            parsed,
                            next_test=repaired_next_test,
                            strategy=repaired_strategy,
                            work_plan=repaired_work_plan,
                        )
                        self.client.journal.record(
                            "reflection_next_test_repaired",
                            original=_clip_text(original_next_test, 200),
                            repaired=_clip_text(repaired_next_test, 200),
                        )
                        return parsed, model_turn, stats
                    if model_turn >= max_turns:
                        raise DecisionError(
                            "long-term reasoning repeated or closely paraphrased the previous "
                            "next_test; choose a materially different concrete change"
                        )
                    self.client.journal.record(
                        "long_term_reasoning_retry",
                        reason="repeated_next_test",
                        turn=self.memory.turn + 1,
                        proposed_next_test=_clip_text(parsed.next_test, 200),
                    )
                    stuck = context.get("stuck_analysis") or {}
                    if stuck.get("death_loop"):
                        givers = [
                            str(name)
                            for name in (
                                (context.get("situation") or {}).get(
                                    "available_quest_givers"
                                )
                                or []
                            )
                            if name
                        ][:3]
                        giver_text = (
                            f" Visible yellow_exclamation quest giver(s): {givers}."
                            if givers
                            else ""
                        )
                        rejection_note = (
                            "The proposed next_test repeats or closely paraphrases the previous "
                            "death-blocked plan. "
                            "Do not search for the death-verified objective again in next_test. "
                            "Choose a different phase and a concrete action from current "
                            "observations, such as a named safe destination or heading, another "
                            "visible quest giver, or gear/spell preparation; do not write another "
                            "vague 'move to a safer location' test."
                            + giver_text
                            + options_text
                        )
                    elif prior_attempt.get("progress_since"):
                        rejection_note = (
                            "The proposed next_test repeats or closely paraphrases the last "
                            "recorded next_test. Some progress occurred since that reflection, so "
                            "restate the test as a new concrete action for the current state; "
                            "name a specific direction, heading, observed waypoint, target "
                            "or changed observation precondition."
                            + options_text
                        )
                    else:
                        rejection_note = (
                            "The proposed next_test repeats or closely paraphrases the last "
                            "recorded next_test, and no progress was observed since that "
                            "reflection. "
                            "Choose a materially different concrete next_test grounded in "
                            "current observations. Name a specific direction, heading, "
                            "observed waypoint, target, or changed observation precondition; "
                            "do not restate the same wording."
                            + options_text
                        )
                    messages.extend(
                        [
                            {"role": "assistant", "content": reply.content},
                            {
                                "role": "user",
                                "content": json.dumps(
                                    {
                                        "reflection_rejected": rejection_note,
                                        "previous_next_test": prior_attempt.get("next_test"),
                                        "episodes_since": prior_attempt.get("episodes_since"),
                                        "progress_since": prior_attempt.get("progress_since"),
                                        "concrete_options": reflection_options,
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        ]
                    )
                    continue
                return parsed, model_turn, stats
            if parsed.action == "query_journal":
                tool_name = "journal_query"
                result = self._query_journal(parsed.query, since, until)
            else:
                tool_name = "skill_inspection"
                skill = self.memory.get_skill(parsed.skill_name)
                if skill is None:
                    result = {"found": False, "name": parsed.skill_name}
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
            f"long-term reasoning exceeded its {max_turns}-turn limit without save_reflection"
        )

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

    def _death_recovery_policy(self, context: dict, me: dict) -> str:
        current_map = me.get("map")
        last_giver = context.get("last_quest_giver")
        initial = context.get("initial_position")
        prefer_healer = len(self._recent_death_history()) >= max(
            1, self.limits.death_loop_runs
        )
        safe = None
        if isinstance(initial, dict) and initial.get("map") == current_map:
            safe = initial
        elif (
            isinstance(last_giver, dict)
            and last_giver.get("available") is True
            and last_giver.get("map") == current_map
        ):
            safe = last_giver

        def safe_move_lines(indent: str) -> list[str]:
            return [
                f"{indent}moved = None",
                f"{indent}for _ in range(8):",
                f"{indent}    if g.time_remaining < 12:",
                f"{indent}        break",
                f"{indent}    moved = await g.move_to({safe['x']}, {safe['y']}, {safe['z']})",
                f"{indent}    if moved['result'] == 'partial':",
                f"{indent}        continue",
                f"{indent}    if moved['result'] == 'interrupted' and g.time_remaining > 12:",
                f"{indent}        await g.sleep(1)",
                f"{indent}        continue",
                f"{indent}    break",
                f"{indent}return moved or {{'result': 'time_budget_low', "
                f"'position': g.me['position']}}",
            ]

        policy_lines = [
            "async def policy(g):",
            "    if not g.me['dead']:",
            "        return {'result': 'alive'}",
            "    await g.release_spirit()",
            "    await g.sleep(1.0)",
            "    corpse = await g.corpse_query()",
            f"    prefer_healer = {prefer_healer}",
            "    corpse_far = (",
            "        prefer_healer",
            "        or corpse.get('result') != 'found'",
            "        or corpse.get('distance_yards', 999) > 150",
            "    )",
            "    healer = g.nearest(name='Spirit Healer', radius=250)",
            "    if healer is None and corpse_far and corpse.get('result') == 'found':",
            "        for _ in range(25):",
            "            if g.time_remaining < 35:",
            "                break",
            "            await g.sleep(1.0)",
            "            healer = g.nearest(name='Spirit Healer', radius=250)",
            "            if healer is not None:",
            "                break",
            "    if healer is not None and corpse_far:",
            "        p = healer['position']",
            "        for _ in range(3):",
            "            moved = await g.move_to(p['x'], p['y'], p['z'])",
            "            if moved['result'] != 'partial':",
            "                break",
            "        if moved['result'] != 'arrived':",
            "            return moved",
            "        healed = await g.spirit_heal(healer)",
            "        if healed.get('result') != 'resurrected':",
            "            return healed",
        ]
        policy_lines.append("        return healed")
        policy_lines.extend(
            [
            "    if corpse.get('result') == 'found' and corpse.get('map') == g.me['map']:",
            "        for _ in range(3):",
            "            moved = await g.move_to(corpse['x'], corpse['y'], corpse['z'])",
            "            if moved['result'] != 'partial':",
            "                break",
            "        if moved['result'] != 'arrived':",
            "            return moved",
            "        revived = await g.reclaim_corpse()",
            "        for _ in range(3):",
            "            if revived.get('result') != 'delayed':",
            "                break",
            "            delay = min(max(float(revived.get('retry_after') or 0), 1.0), 30.0)",
            "            await g.sleep(delay)",
            "            revived = await g.reclaim_corpse()",
            "        if revived.get('result') == 'resurrected':",
            ]
        )
        if safe is not None:
            policy_lines.extend(safe_move_lines("            "))
        else:
            policy_lines.append("            return revived")
        policy_lines.extend(
            [
                "        return revived",
                "    return corpse",
            ]
        )
        return "\n".join(policy_lines) + "\n"

    def _death_recovery_decision(self, context: dict, me: dict | None) -> AgentDecision:
        live_me = me if isinstance(me, dict) else {}
        current_me = self.api.me
        if isinstance(current_me, dict) and current_me.get("map") is not None:
            live_me = current_me
        return AgentDecision(
            action="run_policy",
            intent="Recover from death",
            plan=(
                "Release spirit and resurrect at a Spirit Healer or reclaim the corpse",
            ),
            expectation="The character is alive and can resume questing",
            policy=self._death_recovery_policy(context, live_me),
            params={},
            timeout=120.0,
        )

    async def _model_exchange(self, *, replan_reason: str | None = None) -> _Exchange:
        context, since, until, summary = await self._context()
        stale_review = context.get("stale_state_review") or {}
        plan_focus = _work_plan_focus(self.memory.work_plan)
        context_stuck = context.get("stuck_analysis") or {}
        context_me = (context.get("client_state") or {}).get("me") or {}
        if context_me.get("dead") is True or self.client.dead:
            self._current_decision_brief = {}
            self.client.journal.record(
                "death_recovery_override",
                reason="character was already dead before model inference",
                action="skipped_model_call",
            )
            return _Exchange(
                until,
                summary,
                self._death_recovery_decision(context, context_me),
                active_quests=context.get("active_quests") or [],
                replan_reason=replan_reason,
            )
        if (
            context_stuck.get("death_loop")
            and context_me.get("dead") is not True
            and not _replan_requires_new_route(replan_reason)
        ):
            death_replan = (
                f"this character died {int(context_stuck.get('recent_death_count') or 0)} "
                "times recently; change the route, encounter or work-plan step instead of "
                "repeating it"
            )
            replan_reason = (
                f"{replan_reason}; {death_replan}" if replan_reason else death_replan
            )
        recent_attackers = [
            attacker
            for attacker in ((context.get("situation") or {}).get("recent_attackers") or [])
            if isinstance(attacker, dict)
        ]
        if (
            _mentions_hostility(
                {
                    "work_plan": self.memory.work_plan,
                    "strategy": self.memory.strategy,
                    "last_reflection": context.get("last_reflection"),
                }
            )
            and not (self.api.me or {}).get("attackers")
            and not recent_attackers
            and context_me.get("dead") is not True
        ):
            hostility_replan = (
                "plan text mentions hostiles, but no active attacker or recent attack is "
                "observed; reassess that premise and continue toward the concrete quest objective"
            )
            if replan_reason and hostility_replan not in replan_reason:
                replan_reason = f"{replan_reason}; {hostility_replan}"
            elif not replan_reason:
                replan_reason = hostility_replan
        if replan_reason:
            context["recent_episodes"] = (context.get("recent_episodes") or [])[-2:]
            context["memories"] = (context.get("memories") or [])[-2:]
            context["long_term_memories"] = (context.get("long_term_memories") or [])[-4:]
            context["skills"] = (context.get("skills") or [])[:4]
            context.pop("last_reflection", None)
            context["replan_request"] = {
                "reason": replan_reason,
                "work_plan_focus": plan_focus,
                "instruction": _replan_instruction(replan_reason),
            }
        episodes = self.memory.recent_episodes(1)
        previous = episodes[-1] if episodes else None
        system = system_prompt()
        base_system_chars = len(system)
        client_state = context.get("client_state") or {}
        me = client_state.get("me") or {}
        dead = me.get("dead") is True
        situation = context.get("situation") or {}
        active_objectives = [
            quest for quest in (context.get("active_quests") or []) if isinstance(quest, dict)
        ]
        active_quest_ids = {
            int(quest["quest_id"])
            for quest in active_objectives
            if isinstance(quest.get("quest_id"), int)
        }
        diagnosis = diagnose_policy_report(
            self.last_report,
            active_quest_ids=active_quest_ids,
            active_quests=situation.get("active_quests") or active_objectives,
        )
        last_result_object = (
            _result_object(self.last_report.get("result"))
            if isinstance(self.last_report, dict)
            else None
        )
        last_progress = (
            self.last_report.get("progress")
            if isinstance(self.last_report, dict)
            else None
        )
        available_givers = [
            giver
            for giver in (situation.get("visible_quest_givers") or [])
            if isinstance(giver, dict)
            and giver.get("quest_marker") == "yellow_exclamation"
        ]
        if (
            available_givers
            and isinstance(self.last_report, dict)
            and self.last_report.get("reason") == "finished"
            and last_result_object is None
            and isinstance(last_progress, dict)
            and last_progress.get("changed") is False
        ):
            names = ", ".join(
                str(giver.get("name") or "quest giver") for giver in available_givers[:3]
            )
            diagnosis.insert(
                0,
                f"A visible yellow_exclamation quest giver is present ({names}). Moving to a "
                "quest giver does not accept a quest: call g.talk_to(npc), then "
                "g.accept_quest(npc, quest_id) for an offered id not in g.quest_log in the "
                "same policy.",
            )
        previous_error = context.get("previous_model_error") or ""
        death_loop = bool((context.get("stuck_analysis") or {}).get("death_loop"))
        death_avoid_positions = (
            _death_hazard_clusters(
                self._recent_death_history(),
                map_id=self.client.map_id,
                base_radius_yards=self.limits.death_hazard_radius_yards,
            )
            if death_loop and not dead
            else []
        )
        known_unsafe_targets = [
            item
            for item in (context.get("unsafe_recent_death_targets") or [])
            if isinstance(item, dict)
        ]
        brief: dict = {}
        if not dead:
            brief = self._live_decision_brief(
                active_objectives,
                situation,
                stale_review=stale_review,
                last_report=self.last_report,
                replan_reason=replan_reason,
                previous_error=previous_error,
                diagnosis=diagnosis,
                work_plan_focus=plan_focus,
                last_reflection=context.get("last_reflection"),
                dialog=client_state.get("dialog"),
                avoid_positions=death_avoid_positions,
                unsafe_recent_death_targets=known_unsafe_targets,
            )
            self._reconcile_missing_waypoint_guidance(context, brief)
            plan_focus = _work_plan_focus(self.memory.work_plan)
            if brief:
                context["decision_brief"] = brief
        self._current_decision_brief = brief

        stuck = context.get("stuck_analysis") or {}
        feedback: dict = {}
        if plan_focus:
            feedback["work_plan_focus"] = plan_focus
        if diagnosis and not dead:
            feedback["diagnosis"] = diagnosis
        if brief.get("policy_instruction") and not dead:
            feedback["policy_instruction"] = brief["policy_instruction"]
        if brief.get("must_move"):
            feedback["must_move"] = True
        if brief.get("turn_in_already_finished"):
            feedback["turn_in_already_finished"] = True
        if brief.get("quest_just_rewarded"):
            feedback["quest_just_rewarded"] = True
        if brief.get("reflection_followup"):
            feedback["reflection_followup"] = brief["reflection_followup"]
        last_progress = (
            self.last_report.get("progress")
            if isinstance(self.last_report, dict)
            else None
        )
        if (
            active_objectives
            and not dead
            and isinstance(last_progress, dict)
            and last_progress.get("changed") is False
        ):
            feedback["active_quest_ids_in_log"] = [
                quest.get("quest_id")
                for quest in active_objectives
                if quest.get("quest_id") is not None
            ]
            feedback["quest_state_note"] = (
                "These quests are already accepted in g.quest_log. Do not call accept_quest "
                "for them; advance or turn in a live objective."
            )
        if brief.get("available_quest_givers"):
            feedback["available_quest_giver_visible"] = brief["available_quest_givers"]
        accepted_quest_reset = context.get("accepted_quest_plan_reset")
        if isinstance(accepted_quest_reset, dict):
            feedback["accepted_quest_plan_reset"] = {
                key: accepted_quest_reset.get(key)
                for key in (
                    "already_accepted_quest_ids",
                    "satisfied_work_step",
                    "authority",
                )
                if accepted_quest_reset.get(key) not in (None, "", [])
            }
        if replan_reason:
            feedback["replan_request"] = {
                "reason": replan_reason,
                "work_plan_focus": plan_focus,
                "instruction": _replan_instruction(replan_reason),
            }
        if (stuck.get("stuck") or stuck.get("objective_stalled")) and not dead:
            feedback["stuck_analysis"] = {
                key: stuck.get(key)
                for key in (
                    "last_intent",
                    "last_report",
                    "consecutive_no_progress",
                    "repeated_policy",
                    "death_loop",
                    "recent_death_count",
                    "recent_deaths",
                    "objective_stalled",
                    "objective_no_progress",
                    "suggestions",
                )
                if stuck.get(key) not in (None, [], "", False)
            }
        if previous_error and not dead:
            feedback["previous_model_error"] = previous_error
        if not dead and (
            "edit's old text must match" in previous_error
            or "revise_policy requires the current last turn" in previous_error
            or "revise_policy edits did not change the source" in previous_error
            or "revise_policy made no change" in previous_error
        ):
            feedback["policy_revision_failure"] = (
                "The previous revise_policy was rejected because its turn or old text did not "
                "match the last policy. Use last_policy.turn and last_policy.source (or call "
                "inspect_policy) for exact edits. If the next step needs a different action, "
                "write a fresh run_policy instead of editing unrelated code."
            )
        last_policy_info = context.get("last_policy") or {}
        used_skill = last_policy_info.get("used_skill")
        if not dead and used_skill and (
            diagnosis or stuck.get("stuck") or stuck.get("objective_stalled")
        ):
            feedback["failing_saved_skill"] = {
                "name": used_skill,
                "instruction": (
                    "The last policy used this saved skill and still hit the reported blocker. "
                    "Inspect or revise that skill, or write a fresh run_policy; do not reuse "
                    "it unchanged."
                ),
            }
        if feedback:
            system += (
                "\n\nCURRENT HOST FEEDBACK (highest priority for this decision):\n"
                + json.dumps(feedback, ensure_ascii=False)
                + (
                    "\nThe previous reply was rejected before execution. Do not repeat that "
                    "edit or copy host feedback text into policy code. Write a fresh run_policy "
                    "for the current objective, or use a valid saved skill."
                    if feedback.get("policy_revision_failure")
                    else "\nUse the observations and suggestions above to choose one concrete "
                    "action for the current "
                    "state. Do not copy host feedback text into policy source."
                )
            )

        death_policy_source = None
        if dead:
            death_policy_source = self._death_recovery_policy(context, me)
            system += (
                "\n\nYOU ARE DEAD:\n"
                "Death recovery overrides every quest and exploration goal. Use this exact "
                "policy with timeout 120. It prefers a visible Spirit Healer when the corpse "
                "is distant or after repeated recent deaths and stops at the graveyard for "
                "reassessment; otherwise it reclaims the corpse and retreats to the remembered "
                "safe location.\n" + death_policy_source
            )
        else:
            system += quest_guidance(context)
        if feedback.get("turn_in_already_finished"):
            system += (
                "\n\nTURN-IN ALREADY FINISHED:\n"
                "Do not call complete_quest, request_reward or choose_reward for the previous "
                "quest again. It is no longer in g.quest_log. Accept a new offer or choose a "
                "new objective."
            )
        if feedback.get("quest_just_rewarded"):
            rewarded = brief.get("quest_just_rewarded") or {}
            quest_text = (
                f"Quest {rewarded.get('quest_id')} "
                if isinstance(rewarded, dict) and rewarded.get("quest_id")
                else "The previous quest "
            )
            system += (
                "\n\nQUEST JUST REWARDED:\n"
                + quest_text
                + "was rewarded and is no longer in g.quest_log. Do not call complete_quest, "
                "request_reward or choose_reward for it again and do not rerun the previous "
                "turn-in policy. Reassess visible quest givers, current offers, active quests "
                "and map_view for the next objective."
            )
        if brief.get("completed_quests"):
            turn_ins = []
            for quest in brief["completed_quests"][:3]:
                npcs = quest.get("speak_with") or []
                target = f" to {npcs[0]}" if npcs else ""
                turn_ins.append(
                    f"Quest {quest.get('quest_id')} {quest.get('title', '')} is complete; "
                    f"turn it in with complete_quest{target} before continuing collection work."
                )
            if turn_ins:
                system += "\n\nCOMPLETED QUEST PRIORITY:\n" + "\n".join(turn_ins)
        if brief.get("partial_objective_note"):
            system += (
                "\n\nOBJECTIVE TARGET FILTER:\n"
                + brief["partial_objective_note"]
            )
        if replan_reason:
            system += (
                "\n\nPLAN REPAIR MODE:\n"
                f"The previous policy requested replanning because: {replan_reason}.\n"
                "Treat this as new evidence. Preserve the overall goal and work_plan where "
                "still valid. Update only the affected step(s) with the optional `work_plan` "
                "field in your action, or switch to the plan's fallback. Then choose one "
                "concrete run_policy/run_skill/revise_policy for the revised step. Do not "
                "repeat the failed action unchanged."
            )
        if previous_error:
            system += (
                "\n\nRESPONSE FORMAT CORRECTION (highest priority):\n"
                f"The previous model reply was rejected: {_clip_text(previous_error, 500)}\n"
                "Return exactly one JSON object with a top-level `action` from "
                "query_journal, inspect_policy, inspect_skill, run_policy, revise_policy, "
                "run_skill, or finish. For code, return "
                '{"action":"run_policy","intent":"...","policy":"async def policy(g):'
                '\\n    ..."} and call g.<method>(...) only inside that function. Do not '
                "return a bare skill description, a natural-language policy, or a GameAPI "
                "method as the top-level action."
            )
        max_context_chars = _prompt_context_char_budget(
            model_input_tokens=self.limits.model_input_tokens,
            base_system_chars=base_system_chars,
            dynamic_system_chars=max(0, len(system) - base_system_chars),
        )
        model_context, prompt_compactions = _compact_prompt_context(
            context, max_context_chars
        )
        if prompt_compactions:
            self.client.journal.record(
                "model_context_compacted",
                mode="decision",
                turn=self.memory.turn + 1,
                trimmed=prompt_compactions,
                context_chars=len(json.dumps(model_context, ensure_ascii=False)),
                max_chars=max_context_chars,
            )
        content = self._model_content(
            model_context,
            model_context.get("client_state") or client_state,
        )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ]
        for _ in range(self.limits.max_queries_per_call + 1):
            reply = await self._complete_with_death_watch(messages)
            if reply is None:
                self.client.journal.record(
                    "character_died_during_inference",
                    turn=self.memory.turn + 1,
                )
                self.client.journal.record(
                    "death_recovery_override",
                    reason="character died during inference",
                    action="cancelled_model_call",
                )
                return _Exchange(
                    until,
                    summary,
                    self._death_recovery_decision(context, me),
                    active_quests=context.get("active_quests") or [],
                    replan_reason=replan_reason,
                )
            if reply.finish_reason == "length":
                raise DecisionError(
                    "model reply hit the output token limit. Return a shorter JSON object and "
                    "a simpler policy with every bracket and quote closed.",
                    journal_until=until,
                )
            try:
                decision = parse_decision(
                    reply.content,
                    last_policy=previous,
                    existing_work_plan=self.memory.work_plan,
                )
            except DecisionError as exc:
                raise DecisionError(
                    _clip_text(f"{exc}; raw reply: {reply.content}", 900),
                    journal_until=until,
                ) from exc
            if decision.action not in ("query_journal", "inspect_skill", "inspect_policy"):
                live_dead = bool(self.client.dead)
                if live_dead and death_policy_source is None:
                    death_policy_source = self._death_recovery_policy(context, me)
                    self.client.journal.record(
                        "character_died_during_inference",
                        turn=self.memory.turn + 1,
                    )
                if (dead or live_dead) and death_policy_source:
                    candidate_source = ""
                    if decision.action in ("run_policy", "revise_policy"):
                        candidate_source = decision.policy or ""
                    elif decision.action == "run_skill" and decision.skill_name:
                        skill = self.memory.get_skill(decision.skill_name)
                        candidate_source = str((skill or {}).get("source") or "")
                    recovery_calls = ("release_spirit(", "spirit_heal(", "reclaim_corpse(")
                    prefer_healer_recovery = "prefer_healer = True" in death_policy_source
                    candidate_prefers_healer = "prefer_healer = True" in candidate_source
                    candidate_uses_healer_only = (
                        "spirit_heal(" in candidate_source
                        and "reclaim_corpse(" not in candidate_source
                    )
                    recovery_valid = any(
                        token in candidate_source for token in recovery_calls
                    ) and (
                        not prefer_healer_recovery
                        or candidate_prefers_healer
                        or candidate_uses_healer_only
                    )
                    if not recovery_valid:
                        self.client.journal.record(
                            "death_recovery_override",
                            reason=(
                                "character died during inference"
                                if live_dead and not dead
                                else (
                                    "repeated deaths require Spirit Healer recovery"
                                    if prefer_healer_recovery
                                    else "model action did not include death recovery while dead"
                                )
                            ),
                            action=decision.action,
                        )
                        decision = AgentDecision(
                            action="run_policy",
                            intent="Recover from death",
                            plan=(
                                "Release spirit and resurrect at a Spirit Healer or reclaim "
                                "the corpse",
                            ),
                            expectation="The character is alive and can resume questing",
                            policy=death_policy_source,
                            params={},
                            timeout=120.0,
                        )
                return _Exchange(
                    until,
                    summary,
                    decision,
                    active_quests=context.get("active_quests") or [],
                    replan_reason=replan_reason,
                )
            if decision.action == "query_journal":
                tool_name = "journal_query"
                result = self._query_journal(decision.query, since, until)
            elif decision.action == "inspect_policy":
                tool_name = "policy_inspection"
                source = previous["policy"] if previous else ""
                offset = decision.query["offset"]
                end = offset + self.limits.max_inspect_skill_chars
                result = {"found": bool(source)}
                if source:
                    result.update(
                        turn=previous["turn"],
                        intent=_clip_text(previous["intent"], 1000),
                        execution=previous["report"].get("execution"),
                        report=compact_policy_report(previous["report"]),
                        source=source[offset:end],
                        offset=offset,
                        next_offset=end if end < len(source) else None,
                    )
                    self.client.journal.record("policy_inspected", turn=previous["turn"])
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
            "alive": not self.client.dead,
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
        for change in _event_progress_changes(observed):
            if change not in changes:
                changes.append(change)
        if any(event["kind"] in ("said", "mail_sent", "mail_read") for event in observed):
            changes.append("communication")
        own_guid = self.client.guid
        if own_guid is not None:
            own = f"0x{own_guid:016X}"
            if any(
                (
                    event["kind"] == "spell_launched"
                    and event.get("caster") == own
                    and event.get("hits")
                )
                or (
                    event["kind"] in ("melee", "spell_damage")
                    and event.get("attacker") == own
                    and event.get("damage", 0) > 0
                )
                for event in observed
            ):
                changes.append("combat")
        if any(event["kind"] == "money_looted" for event in observed):
            changes.append("money")
        if not before["alive"] and after["alive"]:
            changes.append("revived")
        return {
            "changed": bool(changes),
            "changes": changes,
            "moved_yards": round(moved_yards, 2),
            "oscillation": oscillation,
            "died": bool(before["alive"] and not after["alive"]),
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
        policy_source = source or decision.policy
        continuation_allowed = (
            self.limits.policy_continuation_runs > 0
            and _policy_can_continue_movement(policy_source)
        )
        total_budget = max(0.0, float(decision.timeout))
        started_at = time.monotonic()
        total_duration = 0.0
        runs = 0
        last_report: dict | None = None
        recent_deaths = [] if self.client.dead else self._recent_death_history()
        combat_route_handled = _policy_has_combat_handling(policy_source)
        death_hazards = _death_hazard_clusters(
            recent_deaths,
            map_id=self.client.map_id,
            base_radius_yards=self.limits.death_hazard_radius_yards,
        )
        self._active_death_hazards = (
            death_hazards
            if not combat_route_handled
            and len(recent_deaths) >= max(1, self.limits.death_loop_runs)
            else []
        )
        policy_expects_combat = _policy_expects_combat(policy_source)
        watcher = _AttentionWatcher(
            self.client,
            self.limits,
            attack_wake_allowed=lambda: time.monotonic() >= self._attack_wake_ready_at,
            low_health_wake_allowed=not self.client.dead,
            unexpected_attack_wake=(
                not self.client.dead
                and not policy_expects_combat
                and not _policy_moves_through_attacks(policy_source)
            ),
        )
        try:
            while True:
                remaining = total_budget - (time.monotonic() - started_at)
                if runs and (
                    runs - 1 >= self.limits.policy_continuation_runs
                    or remaining < max(0.0, self.limits.policy_continuation_min_seconds)
                ):
                    break
                if remaining <= 0:
                    break
                before_map = self.client.map_id
                before_position = self.client.position
                before_position_xy = (
                    (before_position.x, before_position.y)
                    if before_position is not None
                    else None
                )
                before_quest_log = copy.deepcopy(self.api.quest_log)
                before_inventory = copy.deepcopy(self.api.inventory)
                run = await start_policy(
                    self.api,
                    policy_source,
                    params=decision.params or {},
                    limits=Limits(timeout=remaining if runs else total_budget),
                )
                report_task = asyncio.create_task(run.wait())
                wake_task = watcher.wait()
                try:
                    self._last_policy_source = policy_source
                    self._set_activity("running_policy", decision=decision)
                    done, _ = await asyncio.wait(
                        {report_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if report_task in done:
                        report = report_task.result().as_dict()
                    else:
                        interrupt_detail = watcher.reason
                        if watcher.unexpected_attack:
                            details = watcher.attack_event or {}
                            attacker = details.get("attacker")
                            attacker_name = None
                            if attacker:
                                with contextlib.suppress(TypeError, ValueError):
                                    obj = self.client.objects.get(int(str(attacker), 16))
                                    attacker_name = getattr(obj, "name", None) or None
                            label = attacker_name or str(attacker or "unknown attacker")
                            me = self.client.me
                            health = me.unit_stats().get("health") if me is not None else None
                            interrupt_detail = (
                                f"unexpected attack during a non-combat policy by {label}"
                            )
                            self.client.journal.record(
                                "unexpected_attack_interrupted",
                                attacker=attacker,
                                attacker_name=attacker_name,
                                damage=details.get("damage"),
                                spell=details.get("spell"),
                                health=health,
                                intent=decision.intent,
                            )
                        elif watcher.reason in (
                            "this character was attacked",
                            "a nearby party member was attacked",
                        ):
                            self._attack_wake_ready_at = (
                                time.monotonic() + self.limits.attack_wake_cooldown
                            )
                        run.interrupt(interrupt_detail)
                        report = (await report_task).as_dict()
                except asyncio.CancelledError:
                    run.interrupt("the controller was cancelled")
                    await run.wait()
                    raise
                finally:
                    wake_task.cancel()
                    await asyncio.gather(report_task, wake_task, return_exceptions=True)
                runs += 1
                total_duration += max(0.0, float(report.get("duration") or 0.0))
                last_report = report
                if report.get("reason") != "finished" or self.client.dead:
                    break
                if not continuation_allowed:
                    break
                if before_map != self.client.map_id:
                    break
                if self.api.quest_log != before_quest_log or self.api.inventory != before_inventory:
                    break
                after_position = self.client.position
                moved = 0.0
                if before_position_xy is not None and after_position is not None:
                    moved = math.hypot(
                        after_position.x - before_position_xy[0],
                        after_position.y - before_position_xy[1],
                    )
                if moved < 0.5 or _policy_result_code(report) not in CONTINUABLE_POLICY_RESULTS:
                    break
            assert last_report is not None
            last_report["continuations"] = max(0, runs - 1)
            last_report["duration"] = round(total_duration, 3)
            return last_report
        finally:
            self._active_death_hazards = []
            self._set_activity("thinking", decision=decision)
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
        reflections = 0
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
                    reflections=reflections,
                    last_report=self.last_report,
                    strategy=self.memory.strategy,
                )
            await self._refresh_visibility_if_needed()
            if self.client.closed.is_set():
                continue
            if stop_when is not None and stop_when():
                self._set_activity("stopped")
                return AgentResult(
                    reason="stop_condition",
                    model_calls=calls,
                    policy_runs=policy_runs,
                    reflections=reflections,
                    last_report=self.last_report,
                    strategy=self.memory.strategy,
                )
            if self._long_term_reasoning_due():
                self._set_activity("long_term_reasoning")
                started = self._clock()
                try:
                    reflection, model_turns, reflection_stats = (
                        await self._long_term_reasoning_exchange()
                    )
                except InferenceUnavailable as exc:
                    if not paused:
                        self.client.journal.record(
                            "agent_paused", reason=str(exc), source="inference"
                        )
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
                        reflections=reflections,
                        last_report=self.last_report,
                        strategy={**self.memory.strategy, "error": str(exc)},
                    )
                except _CharacterDiedDuringInference:
                    self._schedule_next_long_term_reasoning()
                    self.client.journal.record(
                        "character_died_during_inference",
                        turn=self.memory.turn + 1,
                    )
                    self._set_activity("thinking")
                    continue
                except DecisionError as exc:
                    calls += 1
                    self._schedule_next_long_term_reasoning()
                    self.client.journal.record(
                        "long_term_reasoning_rejected",
                        reason=_clip_text(str(exc), 240),
                    )
                    self._set_activity("thinking")
                    continue
                except (ClientError, ConnectionError, TimeoutError, RuntimeError) as exc:
                    self._set_activity("paused_world")
                    self.client.journal.record(
                        "agent_waiting_for_world",
                        error=_clip_text(f"{type(exc).__name__}: {exc}", 240),
                    )
                    await asyncio.sleep(retry)
                    retry = min(retry * 2, self.limits.inference_retry_max)
                    continue

                calls += 1
                reflections += 1
                retry = self.limits.inference_retry_initial
                if paused:
                    self.client.journal.record("agent_resumed", source="inference")
                    paused = False
                duration_seconds = round(max(0.0, self._clock() - started), 3)
                turn = self.memory.record_reflection(
                    summary=reflection.summary,
                    diagnosis=reflection.diagnosis,
                    next_test=reflection.next_test,
                    context_stats={
                        **reflection_stats,
                        "memory_updates": len(reflection.memory_updates),
                        "work_plan_updated": reflection.work_plan is not None,
                    },
                    model_turns=model_turns,
                    strategy=reflection.strategy,
                    strategy_updated=reflection.strategy is not None,
                    duration_seconds=duration_seconds,
                )
                memory_ids = self.memory.add_long_term_memories(
                    list(reflection.memory_updates)
                )
                if reflection.work_plan is not None:
                    saved_plan = self.memory.save_work_plan(reflection.work_plan)
                    self._journal_work_plan(
                        saved_plan, source="long_term_reasoning", turn=turn
                    )
                self._schedule_next_long_term_reasoning()
                self._pending_replan = None
                self.client.journal.record(
                    "long_term_reasoning",
                    turn=turn,
                    summary=_clip_text(reflection.summary, 600),
                    diagnosis=_clip_text(reflection.diagnosis, 400),
                    next_test=_clip_text(reflection.next_test, 400),
                    memory_updates=len(memory_ids),
                    strategy_updated=reflection.strategy is not None,
                    work_plan_updated=reflection.work_plan is not None,
                    model_turns=model_turns,
                    duration_seconds=duration_seconds,
                )
                self._set_activity("thinking")
                continue
            self._set_activity("thinking")
            replan_reason = self._pending_replan
            try:
                exchange = await self._model_exchange(replan_reason=replan_reason)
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
                    reflections=reflections,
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
            except (ClientError, ConnectionError, TimeoutError, RuntimeError) as exc:
                self._set_activity("paused_world")
                self.client.journal.record(
                    "agent_waiting_for_world", error=_clip_text(f"{type(exc).__name__}: {exc}", 240)
                )
                await asyncio.sleep(retry)
                retry = min(retry * 2, self.limits.inference_retry_max)
                continue

            calls += 1
            retry = self.limits.inference_retry_initial
            if paused:
                self.client.journal.record("agent_resumed", source="inference")
                paused = False
            decision = exchange.decision
            effective_replan_reason = exchange.replan_reason or replan_reason
            if self.client.dead:
                death_replan = (
                    "character died; review the route, encounter or work_plan step before "
                    "retrying"
                )
                if effective_replan_reason and "died" in effective_replan_reason.casefold():
                    self._pending_replan = effective_replan_reason
                elif effective_replan_reason:
                    self._pending_replan = f"{effective_replan_reason}; {death_replan}"
                else:
                    self._pending_replan = death_replan
            elif decision.revises_turn is not None and _replan_requires_new_route(
                effective_replan_reason
            ):
                error = (
                    "revise_policy rejected: the previous policy died or entered a recent death "
                    "area. Do not edit and resend that route. Update the work_plan current step "
                    "or switch to its fallback, then write a fresh run_policy for a different "
                    "target, route, or preparation."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.memory.advance_journal_cursor(exchange.until)
                self.client.journal.record(
                    "revision_rejected",
                    reason="death_route_replan_required",
                    turn=self.memory.turn + 1,
                )
                self._pending_replan = effective_replan_reason
                continue
            else:
                self._pending_replan = None
            if effective_replan_reason and not self.client.dead:
                focus = _work_plan_focus(
                    exchange.decision.work_plan or self.memory.work_plan
                ) or {}
                self.client.journal.record(
                    "replan_handled",
                    reason=effective_replan_reason,
                    action=exchange.decision.action,
                    intent=_clip_text(exchange.decision.intent, 240),
                    phase=focus.get("phase"),
                    current_step=focus.get("current_step"),
                )
            if decision.action == "finish":
                required_level = required_goal_level(self.goal)
                observed_level = int((self.api.me or {}).get("level") or 0)
                if required_level is not None and observed_level < required_level:
                    error = (
                        f"finish rejected: the goal requires level {required_level}, while this "
                        f"client currently observes level {observed_level}. Continue playing and "
                        "keep working toward the stated goal."
                    )
                    self.memory.set_model_error(error)
                    self.memory.advance_journal_cursor(exchange.until)
                    self.client.journal.record(
                        "finish_rejected",
                        observed_level=observed_level,
                        required_level=required_level,
                        summary=_clip_text(decision.summary, 240),
                    )
                    continue
                self._set_activity("finished", decision=decision)
                return AgentResult(
                    reason="model_finished",
                    model_calls=calls,
                    policy_runs=policy_runs,
                    reflections=reflections,
                    last_report=self.last_report,
                    strategy=self.memory.strategy,
                )

            skill = None
            executed_source = None
            if decision.action == "run_skill":
                skill = self.memory.get_skill(decision.skill_name)
                if skill is None:
                    detail = f"skill not found: {decision.skill_name}"
                    self.memory.set_model_error(
                        "That saved skill is not available. Choose a skill listed in the current "
                        "context or write a new run_policy for the current state."
                    )
                    self.client.journal.record(
                        "skill_rejected", name=decision.skill_name, reason=detail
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
                try:
                    validated_skill = validate_skill(
                        SkillDraft(
                            name=skill["name"],
                            description=skill["description"],
                            parameters=tuple(skill["parameters"]),
                            source=skill["source"],
                        )
                    )
                except ValueError as exc:
                    detail = f"skill {decision.skill_name} is invalid: {exc}"
                    self.memory.set_model_error(
                        "A saved skill failed validation and will no longer be offered. Write a "
                        "fresh run_policy for the current observations instead of retrying it."
                    )
                    self.memory.record_skill_result(
                        decision.skill_name, reason="invalid_source", success=False
                    )
                    self.client.journal.record(
                        "skill_rejected", name=decision.skill_name, reason=detail
                    )
                    self.memory.advance_journal_cursor(exchange.until)
                    continue
                previous_episodes = self.memory.recent_episodes(1)
                previous_report = (
                    previous_episodes[-1].get("report")
                    if previous_episodes
                    else None
                )
                previous_report = previous_report if isinstance(previous_report, dict) else {}
                previous_execution = previous_report.get("execution") or {}
                previous_skill = (
                    previous_execution.get("skill")
                    if isinstance(previous_execution, dict)
                    else None
                )
                previous_saved_skill = (
                    previous_execution.get("saved_skill")
                    if isinstance(previous_execution, dict)
                    else None
                )
                previous_result = previous_report.get("result")
                if isinstance(previous_result, str):
                    try:
                        previous_result = json.loads(previous_result)
                    except json.JSONDecodeError:
                        previous_result = {}
                previous_result_code = (
                    str(previous_result.get("result") or "").lower()
                    if isinstance(previous_result, dict)
                    else ""
                )
                completed_quests = sorted(
                    int(quest_id)
                    for quest_id, status in self.api.quest_log.items()
                    if status.get("complete") is True
                )
                source = validated_skill.source
                completes_quest = any(
                    call in source
                    for call in ("complete_quest(", "request_reward(", "choose_reward(")
                )
                if (
                    completed_quests
                    and previous_skill == skill["name"]
                    and not completes_quest
                ):
                    error = (
                        f"skill {skill['name']} rejected: quest(s) {completed_quests} are "
                        "complete in g.quest_log. Do not reuse the previous collection skill; "
                        "write a fresh run_policy to return to the turn-in NPC and complete the "
                        "quest, or use a turn-in skill that calls complete_quest."
                    )
                    self.memory.set_model_error(error)
                    self.client.journal.record(
                        "skill_rejected",
                        name=skill["name"],
                        reason="completed_quest_turn_in_required",
                    )
                    self.memory.advance_journal_cursor(exchange.until)
                    continue
                if (
                    not self.api.quest_log
                    and previous_result_code == "rewarded"
                    and (
                        skill["name"] in {previous_skill, previous_saved_skill}
                        or completes_quest
                    )
                ):
                    error = (
                        f"skill {skill['name']} rejected: the previous policy completed a quest "
                        "and no active quests remain. Reassess visible quest givers, quest offers "
                        "or a new explicit objective instead of rerunning the completed quest's "
                        "skill."
                    )
                    self.memory.set_model_error(error)
                    self.client.journal.record(
                        "skill_rejected",
                        name=skill["name"],
                        reason="stale_skill_after_reward",
                    )
                    self.memory.advance_journal_cursor(exchange.until)
                    continue
                executed_source = validated_skill.source

            policy_source = executed_source or decision.policy
            unknown_api = _unknown_policy_api_conflict(policy_source)
            if unknown_api is not None:
                if unknown_api == "gather":
                    correction = (
                        "Use g.move_to to travel, g.face/g.attack/g.cast for combat, and "
                        "g.loot/g.loot_item for loot."
                    )
                elif unknown_api == "face_target":
                    correction = "Use g.face(target) to face a visible unit."
                elif unknown_api == "visible_quest_givers":
                    correction = (
                        "Read visible givers from g.decision_brief['available_quest_givers'] "
                        "or query g.nearby(npc_flags=2, quest_marker='yellow_exclamation'), "
                        "or read g.visible_quest_givers."
                    )
                elif unknown_api in ("interact", "interact_with"):
                    correction = (
                        "Use g.talk_to(npc) to open dialog, then g.accept_quest(npc, quest_id) "
                        "or g.complete_quest(npc, quest_id); pass the observed NPC dict."
                    )
                else:
                    correction = "Use only the exact methods and snapshots shown below."
                error = (
                    f"Policy rejected before execution: g.{unknown_api} does not exist in the "
                    f"Policy API. {correction} The complete valid API is under POLICY API."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "unknown_api_rejected",
                    method=f"g.{unknown_api}",
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = f"policy called nonexistent g.{unknown_api}"
                continue
            false_hostility = _false_hostility_policy_conflict(
                policy_source,
                active_attackers=bool((self.api.me or {}).get("attackers")),
                recent_attackers=bool(self._recent_attacker_observations()),
            )
            if false_hostility is not None:
                error = (
                    "Policy rejected before execution: it uses a generic nearby-unit query "
                    f"together with {false_hostility!r} to treat nearby units as hostile, but "
                    "g.me['attackers'] is empty and no recent attack on this character is "
                    "recorded. A generic g.nearby query or npc_flags does not prove hostility; "
                    "it includes friendly, neutral, critter and quest units too. Remove the "
                    "hostile-creature guard and continue the movement or quest action. To "
                    "identify an observed threat, check g.me['attackers'], "
                    "g.nearby(recent_attacker=True), situation.recent_attackers, or an active "
                    "quest target's name/entry."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "false_hostility_policy_rejected",
                    reason=_clip_text(false_hostility, 160),
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "policy treated a generic nearby-creature scan as hostility without an "
                    "observed attacker; remove that guard and continue the quest action"
                )
                continue
            false_turn_in = _false_turn_in_claim_conflict(
                policy_source, exchange.active_quests
            )
            if false_turn_in is not None:
                error = (
                    "Policy rejected before execution: it reports "
                    f"{false_turn_in!r} without calling g.complete_quest, g.request_reward or "
                    "g.choose_reward. g.talk_to only opens dialog. For a completed active "
                    "quest, call g.complete_quest(npc, quest_id), handle request_items with "
                    "g.request_reward, and handle offer_reward with g.choose_reward. If the "
                    "reward fails inventory_full, free a bag slot with g.sell_item or "
                    "g.destroy_item, then retry."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "turn_in_claim_rejected",
                    result=_clip_text(false_turn_in, 80),
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "turn-in policy claimed success without complete_quest or reward actions"
                )
                continue
            unhandled_full_inventory = _inventory_full_unhandled_conflict(
                policy_source, self.last_report
            )
            if unhandled_full_inventory is not None:
                error = (
                    "Policy rejected before execution: the previous reward attempt failed "
                    "inventory_full, but this policy tries g.choose_reward without any action "
                    "that could free a bag slot. First empty a low-value non-quest stack from "
                    "g.inventory_details['items'][i]['guids'] with g.destroy_item(item_guid) or "
                    "g.sell_item(item_guid) to a vendor visible in g.visible_vendors (or call "
                    "g.use_item on a usable consumable), then retry g.choose_reward for the "
                    "completed quest."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "inventory_full_policy_rejected",
                    reason=unhandled_full_inventory,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "reward retry ignored inventory_full; free a bag slot before choose_reward"
                )
                continue
            cleanup_satisfied = _inventory_cleanup_satisfied_conflict(
                policy_source, self._current_decision_brief
            )
            if cleanup_satisfied is not None:
                error = (
                    "Policy rejected before execution: live bag space is already available "
                    "and the inventory-cleanup step is satisfied, so g.destroy_item was not "
                    "run. Do not destroy more items solely to free space. Pursue the active "
                    "quest objective, travel or another live goal; if money is the goal, sell "
                    "a stack to a visible vendor instead."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "inventory_cleanup_policy_rejected",
                    action=cleanup_satisfied,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "inventory cleanup is already satisfied; pursue a live quest objective "
                    "instead of destroying more items"
                )
                continue
            repair_funding = _repair_funding_unhandled_conflict(
                policy_source,
                self.last_report,
                (self.api.me or {}).get("money"),
                recent_reports=[
                    episode.get("report")
                    for episode in self.memory.recent_episodes(6)
                    if isinstance(episode.get("report"), dict)
                ],
            )
            if repair_funding is not None:
                remaining = repair_funding.get("remaining_count")
                remaining_text = (
                    f" with {remaining} damaged item(s) remaining"
                    if isinstance(remaining, int) and remaining > 0
                    else ""
                )
                error = (
                    "Policy rejected before execution: the previous repair attempt failed "
                    "no_repair_update"
                    f"{remaining_text} at {repair_funding.get('previous_money')} copper, and "
                    f"g.me['money'] has not increased (currently "
                    f"{repair_funding.get('current_money')}). Retrying repair now will fail "
                    "again. First earn coin in this same policy: read "
                    "g.inventory_details['items'], choose a low-value non-quest entry, and "
                    "call g.sell_item(entry['guid'], visible_vendor_guid) at a visible vendor "
                    "(or g.loot_money if a lootable corpse has money), then retry "
                    "g.repair_item/g.repair_items. Do not substitute g.destroy_item: "
                    "destroying gives no coin."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "repair_funding_policy_rejected",
                    previous_money=repair_funding.get("previous_money"),
                    current_money=repair_funding.get("current_money"),
                    remaining_count=remaining,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "the previous repair failed no_repair_update and g.me['money'] has not "
                    "increased; sell a low-value non-quest item before retrying repair"
                )
                continue
            async_conflict = _policy_async_contract_conflict(policy_source)
            if async_conflict is not None:
                notes = []
                missing = async_conflict["missing_await"]
                unexpected = async_conflict["unexpected_await"]
                if missing:
                    methods = ", ".join(f"g.{name}" for name in missing)
                    notes.append(
                        f"async GameAPI action(s) {methods} were called without await; use "
                        "`await g.method(...)` for each."
                    )
                if unexpected:
                    methods = ", ".join(f"g.{name}" for name in unexpected)
                    notes.append(
                        f"synchronous GameAPI call(s) {methods} were awaited; call them directly "
                        "without `await`."
                    )
                error = (
                    "Policy rejected before execution: "
                    + " ".join(notes)
                    + " g.nearby, g.nearest, g.sightings and g.journal are synchronous; "
                    "g.talk_to, g.accept_quest, g.move_to, g.explore, g.attack and g.cast "
                    "are async."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "policy_await_rejected",
                    missing_await=missing,
                    unexpected_await=unexpected,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "policy used async/sync GameAPI calls incorrectly; add or remove await"
                )
                continue
            talk_to_conflict = _talk_to_name_policy_conflict(
                policy_source, params=decision.params or {}
            )
            if talk_to_conflict is not None:
                target_name = talk_to_conflict["name"]
                error = (
                    "Policy rejected before execution: g.talk_to received the name string "
                    f"{target_name!r}, but it requires an observed NPC observation or numeric "
                    "GUID. Resolve the target first: "
                    f"npc = g.nearest(name={target_name!r}, radius=150); if npc is not None: "
                    "move to npc['position'] until arrived, then await g.talk_to(npc). If the "
                    "NPC is not visible, use g.last_quest_giver or an observed waypoint before "
                    "calling talk_to."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "talk_to_name_rejected",
                    name=target_name,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "policy passed an NPC name string to g.talk_to instead of an observed target"
                )
                continue
            if not self.client.dead and not _policy_has_combat_handling(policy_source):
                current_brief = self._current_decision_brief or {}
                blocked_explore_headings = [
                    str(heading)
                    for heading in (current_brief.get("blocked_explore_headings") or [])
                    if isinstance(heading, str)
                ]
                explore_conflict = _blocked_explore_heading_policy_conflict(
                    policy_source,
                    blocked_explore_headings,
                    params=decision.params or {},
                )
                if explore_conflict is not None:
                    safe_heading = current_brief.get("safe_explore_heading")
                    safe_text = (
                        f" Use safe_explore_heading {safe_heading!r} or another heading from "
                        "safe_explore_headings, or an observed safe waypoint."
                        if safe_heading
                        else " Choose an observed safe waypoint or change the target or "
                        "preparation."
                    )
                    headings_text = ", ".join(
                        repr(heading) for heading in explore_conflict["headings"]
                    )
                    error = (
                        "Policy rejected before execution: g.explore repeats blocked "
                        f"heading(s) {headings_text} from recent turns. Do not fall back to "
                        "a heading listed in decision_brief.blocked_explore_headings."
                        + safe_text
                        + " Update the work_plan."
                    )
                    self.memory.set_model_error(_clip_text(error, 900))
                    self.client.journal.record(
                        "blocked_explore_heading_policy_rejected",
                        headings=explore_conflict["headings"],
                        safe_heading=safe_heading,
                    )
                    self.memory.advance_journal_cursor(exchange.until)
                    self._pending_replan = (
                        "policy repeated a blocked explore heading; choose a different "
                        "heading or safe waypoint"
                    )
                    continue
                death_history = self._recent_death_history()
                if len(death_history) >= max(1, self.limits.death_loop_runs):
                    current = self.client.position
                    death_hazards = _death_hazard_clusters(
                        death_history,
                        map_id=self.client.map_id,
                        base_radius_yards=self.limits.death_hazard_radius_yards,
                    )
                    death_conflict = _death_zone_policy_conflict(
                        policy_source,
                        death_hazards,
                        map_id=self.client.map_id,
                        current_position=(
                            (current.x, current.y, current.z) if current is not None else None
                        ),
                        radius_yards=self.limits.death_hazard_radius_yards,
                    )
                    if death_conflict is not None:
                        brief = self._current_decision_brief or {}
                        givers = [
                            str(giver.get("name"))
                            for giver in (brief.get("available_quest_givers") or [])
                            if isinstance(giver, dict) and giver.get("name")
                        ]
                        giver_text = (
                            f" Visible yellow_exclamation quest giver(s): "
                            f"{', '.join(givers[:3])}."
                            if givers
                            else ""
                        )
                        error = (
                            "Policy rejected before execution: g.move_to targets "
                            f"{death_conflict['destination']}, "
                            f"{death_conflict['distance_yards']:g} yards from a recent death "
                            f"position {death_conflict['recent_death_position']} after "
                            f"{death_conflict['death_count']} recent deaths. Choose a different "
                            "route, target, or preparation and update the work_plan."
                            + giver_text
                        )
                        self.memory.set_model_error(_clip_text(error, 900))
                        self.client.journal.record(
                            "death_zone_policy_rejected",
                            destination=death_conflict["destination"],
                            recent_death_position=death_conflict[
                                "recent_death_position"
                            ],
                            death_count=death_conflict["death_count"],
                        )
                        self.memory.advance_journal_cursor(exchange.until)
                        self._pending_replan = (
                            "policy targeted a recorded death area; choose a different route, "
                            "target or preparation"
                        )
                        continue
            if _dangerous_route_without_combat_handling(
                policy_source, self._current_decision_brief
            ):
                error = (
                    "Policy rejected before execution: this character has observed recent "
                    "attackers, and this movement policy has no explicit attacker "
                    "handling. Handing back to slow inference while under attack would leave "
                    "the character idle. "
                    "Include an attacker branch using g.me['attackers'] or "
                    "g.nearest(recent_attacker=True, alive=True) and fight or retreat before "
                    "returning, or update the work_plan to a visibly safe target."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "dangerous_route_policy_rejected",
                    reason="missing_attack_handling",
                    turn=self.memory.turn + 1,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "recent attackers or deaths require an explicit fight-or-retreat branch in "
                    "movement policies"
                )
                continue
            target_conflict = _objective_target_conflict(
                policy_source, decision.params, exchange.active_quests
            )
            if target_conflict:
                completed = target_conflict["completed"][0]
                remaining = target_conflict["remaining"]
                remaining_text = ", ".join(
                    f"creature_id {item['creature_id']} ({item.get('label') or 'target'}, "
                    f"{item.get('current')}/{item.get('required')})"
                    for item in remaining
                )
                error = (
                    f"Policy rejected before execution: it asks g.nearest/g.nearby to target "
                    f"creature_id {completed['creature_id']} "
                    f"({completed.get('label') or 'target'}), but that objective for quest "
                    f"{completed.get('quest_id')} is already complete at "
                    f"{completed.get('current')}/{completed.get('required')}. Remove completed "
                    f"creature_id values from target filters and query only: {remaining_text}."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "objective_target_rejected",
                    quest_id=completed.get("quest_id"),
                    completed_creature_id=completed.get("creature_id"),
                    remaining_creature_ids=[
                        item["creature_id"] for item in remaining
                    ],
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = "policy targeted an already completed objective"
                continue
            item_conflict = _item_world_target_conflict(
                policy_source, decision.params, exchange.active_quests
            )
            if item_conflict:
                label = item_conflict.get("label") or "required item"
                item_id = item_conflict.get("item_id")
                item_ref = f"{label} (item_id {item_id})" if item_id else label
                error = (
                    f"Policy rejected before execution: {item_ref} is an inventory item required "
                    f"by quest {item_conflict.get('quest_id')}, not a creature or gameobject. "
                    f"{item_conflict.get('query')} cannot observe an inventory item. Read the "
                    "quest objective/details and the client-observed creature matches in "
                    "decision_brief or situation, query that creature by name or entry, then "
                    "move, fight and loot it in the same policy."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "item_target_rejected",
                    quest_id=item_conflict.get("quest_id"),
                    item_id=item_id,
                    label=label,
                    query=item_conflict.get("query"),
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "policy queried an inventory item as a visible world target"
                )
                continue
            spell_conflict = _spell_cast_conflict(
                policy_source, decision.params, set(self.client.spells)
            )
            if spell_conflict:
                spell_id = spell_conflict["spell_id"]
                name = spell_conflict.get("name") or "unnamed spell"
                reason = spell_conflict.get("reason")
                detail = {
                    "passive_spell": "a passive ability",
                    "no_effect_description": (
                        "an entry with no observed effect description"
                    ),
                    "not_in_spellbook": "not in the client-observed spellbook",
                    "not_spell_id": (
                        "not an exact name in the client-observed spellbook or an observed "
                        "integer spell id"
                    ),
                    "ambiguous_spell_name": "an ambiguous observed spell name",
                }.get(reason, "not castable as an active ability")
                spell_ref = repr(spell_id) if isinstance(spell_id, str) else spell_id
                error = (
                    f"Policy rejected before execution: g.cast({spell_ref}) refers to "
                    f"{name!r}, which is {detail}. Choose a spell id by matching the observed "
                    "g.me['spellbook'] name and description (with passive=false for an active "
                    "ability) or pass that exact observed spellbook name, or use g.attack and "
                    "the combat loop instead."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "spell_cast_rejected",
                    spell_id=spell_id,
                    name=name,
                    reason=reason,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "policy tried to cast a passive or placeholder spell"
                )
                continue
            dialog_conflict = _stalled_dialog_continuation_conflict(
                policy_source, exchange.active_quests, self.last_report
            )
            if dialog_conflict:
                active_offers = dialog_conflict.get("active_quest_ids") or []
                fresh_offers = dialog_conflict.get("fresh_offer_ids") or []
                dialog_kind = dialog_conflict.get("dialog_kind") or "quest"
                if dialog_kind == "offer_reward":
                    action = (
                        "A reward offer is already open. Do not call talk_to again; call "
                        "g.choose_reward(npc, quest_id, choice) in this policy."
                    )
                elif active_offers:
                    action = (
                        f"The previous dialog listed active quest(s) {active_offers} already in "
                        "g.quest_log. Do not call talk_to again; call g.complete_quest(npc, "
                        "quest_id) for the active quest and handle request_items or offer_reward "
                        "in this policy."
                    )
                    if fresh_offers:
                        action += (
                            f" Fresh offer(s) {fresh_offers} may be accepted after handling the "
                            "active quest."
                        )
                else:
                    action = (
                        f"The previous dialog offered fresh quest(s) {fresh_offers}. Do not "
                        "call talk_to again; call g.accept_quest(npc, quest_id) for an offered "
                        "id not in g.quest_log in this policy."
                    )
                error = f"Policy rejected before execution: {action}"
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "dialog_continuation_rejected",
                    dialog_kind=dialog_kind,
                    active_quest_ids=active_offers,
                    fresh_offer_ids=fresh_offers,
                )
                self.memory.advance_journal_cursor(exchange.until)
                self._pending_replan = (
                    "policy repeated talk_to after a quest dialog instead of continuing it"
                )
                continue
            fingerprint = policy_fingerprint(decision, policy_source)
            turn = self.memory.save_strategy(
                intent=decision.intent,
                plan=list(decision.plan),
                expectation=decision.expectation,
                cursor=exchange.until,
            )
            if decision.work_plan is not None:
                saved_plan = self.memory.save_work_plan(decision.work_plan)
                self._journal_work_plan(saved_plan, source="policy", turn=turn)
            before = self._progress_snapshot()
            report = await self._run_policy(decision, source=executed_source)
            await self._settle_after_policy()
            report["progress"] = self._progress_delta(before, self._progress_snapshot())
            succeeded = _policy_succeeded(report)
            memory_ids = []
            if decision.memory_updates:
                if _memory_updates_grounded(report, succeeded):
                    memory_ids = self.memory.add_memories(list(decision.memory_updates))
                else:
                    self.client.journal.record(
                        "memory_updates_skipped",
                        turn=turn,
                        count=len(decision.memory_updates),
                        reason=_skill_outcome_reason(report),
                    )
            report["execution"] = {
                "params": decision.params or {},
                "timeout": decision.timeout,
                "skill": decision.skill_name,
                "memory_updates_saved": len(memory_ids),
                "memory_updates_skipped": len(decision.memory_updates) - len(memory_ids),
                "saved_skill": (
                    decision.save_skill.name
                    if succeeded and decision.save_skill is not None
                    else None
                ),
                "revises_turn": decision.revises_turn,
                "work_plan_updated": decision.work_plan is not None,
            }
            replan_requested = _policy_replan_reason(
                report, quest_log=self.api.quest_log
            )
            if (
                replan_requested is None
                and replan_reason is None
                and report.get("reason") == "finished"
                and (report.get("progress") or {}).get("changed") is False
            ):
                previous_episodes = self.memory.recent_episodes(1)
                previous_progress = (
                    (previous_episodes[-1].get("report") or {}).get("progress")
                    if previous_episodes
                    else None
                )
                if (
                    isinstance(previous_progress, dict)
                    and previous_progress.get("changed") is False
                ):
                    replan_requested = (
                        "two consecutive policies made no observed progress"
                    )
            if (
                replan_requested
                and _replan_claims_hostility(replan_requested)
                and not (self.api.me or {}).get("attackers")
            ):
                previous_reason = replan_requested
                recent_attackers = self._recent_attacker_observations()
                if recent_attackers:
                    history_text = (
                        "Recent observed attackers in the last 10 minutes: "
                        + ", ".join(
                            f"{attacker.get('name') or attacker.get('guid')} "
                            f"({attacker.get('last_seen_seconds_ago', '?')}s ago)"
                            for attacker in recent_attackers[:3]
                        )
                        + "."
                    )
                else:
                    history_text = (
                        "No attacks on this character appear in the recent journal."
                    )
                error = (
                    f"Policy returned needs_replan ({previous_reason}), but "
                    "g.me['attackers'] is empty. npc_flags=0 only excludes quest/service NPCs; "
                    "it does not prove hostility. "
                    + history_text
                    + " Do not stop for every nearby creature: use g.me['attackers'], "
                    "situation.recent_attackers, health and active quest targets to identify "
                    "a concrete danger, then continue the travel or quest step."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "hostility_reassessment_feedback",
                    turn=turn,
                    previous_reason=_clip_text(previous_reason, 160),
                    recent_attackers=[
                        {
                            "name": attacker.get("name"),
                            "guid": attacker.get("guid"),
                            "last_seen_seconds_ago": attacker.get(
                                "last_seen_seconds_ago"
                            ),
                        }
                        for attacker in recent_attackers[:3]
                    ],
                )
                replan_requested = (
                    "No active attacker was observed; npc_flags=0 does not prove hostility. "
                    + history_text
                    + " Continue the travel or quest step and check g.me['attackers'] or "
                    "active quest targets for a concrete danger."
                )
            if replan_requested:
                report["replan_requested"] = replan_requested
                self._pending_replan = replan_requested
                focus = _work_plan_focus(self.memory.work_plan) or {}
                self.client.journal.record(
                    "replan_requested",
                    turn=turn,
                    reason=replan_requested,
                    phase=focus.get("phase"),
                    current_step=focus.get("current_step"),
                )
            self.memory.record_episode(
                summary=exchange.summary,
                report=report,
                policy=policy_source,
                policy_fingerprint=fingerprint,
                intent=decision.intent,
            )
            result_value = report.get("result")
            if isinstance(result_value, str):
                try:
                    result_value = json.loads(result_value)
                except json.JSONDecodeError:
                    result_value = {}
            result_code = (
                str(result_value.get("result") or "").lower()
                if isinstance(result_value, dict)
                else ""
            )
            completed_quest_id = (
                result_value.get("quest_id")
                if isinstance(result_value, dict)
                else None
            )
            still_complete_quests = sorted(
                int(quest_id)
                for quest_id, status in self.api.quest_log.items()
                if isinstance(status, dict)
                and status.get("complete") is True
                and (
                    not isinstance(completed_quest_id, int)
                    or int(quest_id) == completed_quest_id
                )
            )
            if result_code in (
                "quest_turned_in",
                "turned_in",
                "quest_completed",
                "turn_in_complete",
            ) and still_complete_quests:
                error = (
                    f"The policy reported {result_code!r}, but completed quest(s) "
                    f"{still_complete_quests} remain in g.quest_log. A turn-in is only verified "
                    "by an observed reward; call g.complete_quest and handle request_reward/"
                    "choose_reward. If choose_reward fails inventory_full, free a bag slot "
                    "with g.sell_item or g.destroy_item and retry."
                )
                self.memory.set_model_error(_clip_text(error, 900))
                self.client.journal.record(
                    "turn_in_unverified",
                    result=result_code,
                    quest_ids=still_complete_quests,
                )
                self._pending_replan = (
                    "reported turn-in was not verified; completed quests remain in g.quest_log"
                )
            stale_turn_in_failure = any(
                isinstance(failure, dict)
                and failure.get("action")
                in ("complete_quest", "request_reward", "choose_reward")
                and str(failure.get("reason") or "") == "not_in_log"
                for failure in (report.get("failed_actions") or [])
            )
            if not self.api.quest_log and (
                result_code in ("rewarded", "not_in_log") or stale_turn_in_failure
            ):
                self._complete_current_work_step(turn, quest_id=completed_quest_id)
                self.memory.clear_strategy()
                self.client.journal.record(
                    "plan_reset_after_turn_in",
                    turn=turn,
                    reason="quest_rewarded" if result_code == "rewarded" else "stale_turn_in",
                )
            elif (
                result_code == "accepted"
                and isinstance(completed_quest_id, int)
                and completed_quest_id in self.api.quest_log
            ):
                self._complete_current_work_step(
                    turn, quest_id=completed_quest_id, accepted=True
                )
                self.memory.clear_strategy()
                self.client.journal.record(
                    "plan_reset_after_accept",
                    turn=turn,
                    quest_id=completed_quest_id,
                )
            if skill is not None:
                reason = _skill_outcome_reason(report)
                self.memory.record_skill_result(skill["name"], reason=reason, success=succeeded)
                self.client.journal.record(
                    "skill_used",
                    name=skill["name"],
                    success=succeeded,
                    reason=reason,
                    turn=turn,
                    policy_reason=report["reason"],
                )
            if decision.save_skill is not None:
                if succeeded:
                    self.memory.save_skill(decision.save_skill)
                    self.memory.record_skill_result(
                        decision.save_skill.name,
                        reason="saved after observed progress",
                        success=True,
                    )
                    self.client.journal.record(
                        "skill_saved", name=decision.save_skill.name, turn=turn
                    )
                else:
                    self.client.journal.record(
                        "skill_save_skipped",
                        name=decision.save_skill.name,
                        reason=_skill_outcome_reason(report),
                        turn=turn,
                    )
            if decision.save_skill_error:
                message = (
                    "The policy still ran, but its optional save_skill was ignored: "
                    f"{decision.save_skill_error}. Continue from the observed result; if a "
                    "skill is still useful, make save_skill.parameters exactly match the "
                    "policy arguments or omit save_skill."
                )
                self.memory.set_model_error(_clip_text(message, 900))
                self.client.journal.record(
                    "skill_save_skipped",
                    reason=_clip_text(decision.save_skill_error, 240),
                    turn=turn,
                )
            self.last_report = report
            policy_runs += 1
            self.client.journal.record(
                "agent_turn",
                turn=turn,
                intent=decision.intent,
                policy_reason=report["reason"],
                skill=skill["name"] if skill is not None else None,
                revises_turn=decision.revises_turn,
                progress_changed=report["progress"]["changed"],
                progress_changes=report["progress"]["changes"],
                replan_requested=replan_requested,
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
            reflections=reflections,
            last_report=self.last_report,
            strategy=strategy,
        )
