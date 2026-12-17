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
from wowswarm.agent.map_views import build_map_view, world_map_url, zone_map_url
from wowswarm.agent.memory import AgentMemory, MemoryUpdate, SkillDraft, validate_skill
from wowswarm.agent.minimap import discovery_names, minimap_url
from wowswarm.agent.quest_guidance import quest_guidance
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.journal import Journal
from wowswarm.client.quests import quest_target_summary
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


def _memory_text_is_placeholder(text: str) -> bool:
    return text.strip().rstrip(".").casefold() in GENERIC_MEMORY_TEXTS

SYSTEM_PROMPT = """You are one World of Warcraft 1.12.1 player. Use only observations received by
this client, never server/database/observer data or other characters' state.
Communicate only by /say and in-game mail.

Reply with exactly one JSON object and no prose, under 1,200 tokens.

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
arguments.

3. Run a new policy:
{
  "action": "run_policy",
  "intent": "one concrete outcome",
  "plan": ["short step"],
  "expectation": "what the client should observe",
  "policy": "async def policy(g):\\n    ...",
  "params": {},
  "timeout": 45,
  "memory_updates": [],
  "save_skill": {
    "name": "short_name",
    "description": "what it does",
    "parameters": []
  }
}
save_skill is optional. Its parameters must exactly match the function args.
memory_updates is optional. Each item is
{"kind": "semantic|episodic|procedural|social", "text": "specific fact proved by this turn"}.
Never write generic placeholders such as "durable lesson".

4. Reuse a saved skill:
{
  "action": "run_skill",
  "name": "skill_name",
  "params": {"arg": "value"},
  "intent": "why now",
  "plan": ["use saved skill"],
  "expectation": "what should change",
  "timeout": 45,
  "memory_updates": []
}

5. Finish only when client evidence proves the goal:
{"action": "finish", "summary": "client evidence that completes the goal"}

PRIORITY RULES
- If g.me["dead"] is true, death recovery is the only priority. Do not search for
  quests or attack until g.me["dead"] becomes false.
- Use context.goal to choose your next action. When questing supports the goal,
  context.active_quests shows accepted work. Decide whether to advance it, recover,
  fight, travel, or seek other opportunities based on the current observations.
  Choose target names, ids and targets from context.client_state.quest_targets,
  context.client_state.quests or g.quest_info and put them as policy literals.
- Policy code cannot read the JSON context. There is no g.context,
  g.client_state or g.active_quests. Inside a policy use only the g API,
  g.quest_log, g.quests, g.dialog, g.inventory and g.nearby().
- To look for offered quests, use a visible yellow_exclamation quest giver:
  g.nearby(npc_flags=2, quest_marker="yellow_exclamation"). Gameobject quest
  givers have gameobject_type == 2. If none is visible, explore by moving to a
  position copied from an observed nearby object. Do not use random numbers or
  invent coordinates; no_path and end off the mesh mean the target is invalid.
  A gray_question_mark or other question-mark marker is not a new offer. A quest
  id already in g.quest_log is accepted; never call accept_quest for it. If
  talk_to returns gossip or quest_list whose offered ids are all already in
  g.quest_log, do not repeat talk_to there; advance an active objective or move on.
- If context.stuck_analysis.stuck is true, compare the previous actions and
  observations. Change the target, destination or action if the result is
  likely to repeat. A clean return requires observed progress to count as a
  skill success. Check report.progress and the reported action outcomes.
- Re-read context.goal on every turn and use observed results to track which
  steps are already complete. Do not repeat a completed step.
- If the last policy failed or a required step is still missing, inspect it and
  revise only the part that caused the outcome. If it succeeded, do not revise
  it again; continue with the next unfinished step.
- Include save_skill on the action that proves a reusable policy works. Its
  parameters must match the function arguments. When a saved skill fits the next
  step, call run_skill with new params instead of editing its source.
- You choose your own strategy and tactics. No hidden planner selects abilities,
  targets or loot for you. Try actions supported by the current observations,
  inspect their results, and save a skill only after the outcome teaches you
  that the procedure works.

POLICY API
__API_REFERENCE__

OBSERVATIONS
- g.me: character description, position, map, money, xp and learned spell ids.
  g.me["spellbook"] entries have keys id, name, rank, description and passive.
  Missing metadata has empty text fields and passive=None. Choose a useful spell
  from the names and descriptions in context and pass its id to g.cast.
- g.quest_log: accepted quests by id with counters and complete/failed flags.
- g.quests: received quest data plus derived objective targets.
  g.quest_info(qid) queries a known quest.
- g.quest_targets: client-derived summary for accepted quests with objective_text,
  speak_with, kill_targets and item_targets.
- g.nearby(radius, **filters) and g.nearest(...) are synchronous. npc_flags
  filters are bitmasks, so npc_flags=2 finds quest giver bit 2 even when other
  flags are set. Other filters accept an exact value or a list of allowed
  values. Use alive=True for live targets and lootable=True for corpses
  marked for looting by the server. g.observe(target) refreshes the same GUID or
  returns None outside view. A target dict from an earlier call never updates.
  g.me["attacking"] is the current autoattack target GUID, or None.
  Positions are {"x", "y", "z", "o"}. World +x is north and +y is west.
- g.sightings(name=..., entry=...) gives prior client sightings on this map,
  with coordinates, bearing and distance from here. A sighting is a place to
  search. Use g.nearby to confirm any creature is present now.
- g.spatial contains recent_waypoints and explored_area_flags. The flags come
  from the character's in-game map discoveries. Waypoints show where you
  have walked. Use them together with quest directions or sightings to pick
  somewhere to check. g.move_heading("north", 25) walks a compass step.
- context.map_view is this client's structured map view. zone_map.position.percent
  is [west-to-east, north-to-south] inside the current zone frame. world_map
  places the character on the continent map. Use bounds (world x=north,
  y=west), discovered_areas, visited_points, quest_sightings and
  discovered_subzones to understand where you are, where you have searched, and
  which nearby geography or landmarks remain relevant to an active quest.
  zone_map.subzones and world_map.discovered_zone_locations include projected
  percent positions only for places this client has already discovered.
- context.situation condenses the current map position, active quest objective
  text/directions, visible matching units and prior sightings, recent policy
  outcomes, zone-frame distances to the north/south/east/west edges, and a coarse
  likely_blocker label. Verify its raw evidence and use it to identify what is
  blocking the next step.
- g.inventory is a list of dictionaries with guid, numeric entry, type and
  count. Compare the numeric entry; the client does not provide display names.
- context.client_state.visible_quest_givers includes quest_status and
  quest_marker. yellow_exclamation means an available quest; question marks are
  turn-in/incomplete states; chat_bubble is conversation.
- context.client_state.quest_targets gives objective_text, speak_with names,
  kill_targets and item_targets for accepted quests. The context contains only
  accepted quests and current offers.
- context.initial_position is the map and x/y/z where this client first observed
  the character in the world. It is a waypoint if you want to revisit the area.
- context.long_term_memories contains durable lessons distilled during periodic
  long-term reasoning. Use them as prior experience, while checking every claim
  against the current client observations.
- context.last_reflection, when present, is your own recent long-term diagnosis
  and next_test. Test that concrete change in this policy. If the observations
  still do not progress, adapt instead of repeating the same test.
- context.last_quest_giver is the most recent quest giver position this client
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
- When quest text or your plan names a distant settlement, road, pass or
  landmark, keep that travel plan across turns. Run the policy long enough (up to
  the 120-second limit) to make a visible route change instead of returning after
  one 25-yard step, and check g.nearby, g.me["position"] and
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
- Read objective_text, speak_with, kill_targets and
  item_targets from the context and g.quest_targets. Derive the concrete target
  from your own observations; do not guess from an example another character
  once used. Quest names and ids can change at any level or zone.
- If an objective names an NPC, find that observed NPC by name, move into range
  and use complete_quest(npc, quest_id). A completed objective is an opportunity
  to collect the quest reward. If it offers a reward, choose_reward completes it.
- If the required NPC or creature is not currently visible, continue exploring
  in bounded steps using nearby observed landmarks and any direction stated in
  the quest text. Returning immediately leaves the objective unchanged. When
  context.last_quest_giver names the required NPC, use its client-observed
  coordinates to return to that remembered location. Derived coordinates from
  g.me["position"] in a direction stated by the quest are allowed; random
  destinations are not.
- A kill_target gives a creature entry. An item_target gives an inventory item,
  not necessarily a creature entry. Read the objective text and inspect nearby
  objects to decide which creature can supply it; observe the inventory and
  quest log after killing and looting to learn whether your choice worked.
- To accept a quest: move to a yellow_exclamation giver and call
  talk_to(npc). The result may be gossip with a quests list, quest_details with
  quest_id, or quest_list. For kind="quest_list", offers are in reply["quests"]
  (the same list as raw reply["quest_items"]). A quest_details reply exposes its
  id at reply["quest_id"] and also as a one-item reply["quests"] list. Check both
  keys, choose an offered id not in g.quest_log and call
  accept_quest(npc, quest_id). Never accept a quest already in g.quest_log.
  After accept_quest returns accepted, do not try to accept that same id again;
  hold it in g.quest_log and advance or turn in its objective.
- Exact results: move_to="arrived"; talk_to="opened" and kind gossip or
  quest_details or quest_list; accept_quest="accepted"; complete_quest kind
  "offer_reward" or "request_items" with result="opened"; choose_reward="rewarded".
  For request_items with completable=true, call request_reward to open the offer.
  If g.dialog already has an offer_reward for the quest and NPC, choose directly.
- g.attack returns "started" immediately; it does not wait for the creature to
  die. g.cast returns "launched" before the spell's impact. If a later action
  depends on an outcome, inspect g.nearby and g.journal in the same policy and
  continue only after the client has observed that outcome. A visible corpse
  can disappear, so inspect it and decide promptly whether to take its loot.
  A low-level fight can outlast a short fixed loop: keep checking until the
  target dies or the policy budget is nearly spent, and do one final g.observe
  after the loop before returning a no-lootable-corpse failure. Move into melee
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

Turn in a completed quest. Choose a step (dx, dy) only when the quest directions
support it, or reuse a client-observed waypoint for the same NPC.
async def policy(g, name, quest_id, choice=0, dx=0, dy=0):
    npc = g.nearest(name=name, radius=150)
    if npc is None:
        sightings = g.sightings(name=name)
        known = g.last_quest_giver
        if sightings and sightings[0]["yards"] > 10:
            p = sightings[0]["position"]
            moved = await g.move_to(p["x"], p["y"], p["z"])
        elif known and known["name"] == name and known["map"] == g.me["map"]:
            moved = await g.move_to(known["x"], known["y"], known["z"])
        else:
            p = g.me["position"]
            moved = await g.move_to(p["x"] + dx, p["y"] + dy, p["z"])
        if moved["result"] != "arrived":
            return moved
        npc = g.nearest(name=name, radius=150)
        if npc is None:
            return {"result": "searched_waypoint", "position": g.me["position"]}
    p = npc["position"]
    moved = await g.move_to(p["x"], p["y"], p["z"])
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
opener or an attack ability when you have the required resource. Use the
observed spell id in await g.cast(spell_id, target); use autoattack as needed.
For a next-swing ability, start autoattack before casting it. Use timeout 120
for this template so a longer low-level fight can finish.
async def policy(g, spell_id=None, self_cast=False, heading=None):
    target = g.nearest(name="PLACEHOLDER_OBSERVED_TARGET", radius=150, alive=True)
    if target is None:
        sightings = g.sightings(name="PLACEHOLDER_OBSERVED_TARGET")
        if sightings and sightings[0]["yards"] > 10:
            p = sightings[0]["position"]
            moved = await g.move_to(p["x"], p["y"], p["z"])
        elif heading:
            moved = await g.move_heading(heading, 30)
        else:
            return {"result": "no_search_destination"}
        if moved["result"] not in ("arrived", "partial"):
            return moved
        target = g.nearest(name="PLACEHOLDER_OBSERVED_TARGET", radius=150, alive=True)
    if target is None:
        return {"result": "searched_waypoint", "position": g.me["position"]}
    p = target["position"]
    moved = await g.move_to(p["x"], p["y"], p["z"])
    if moved["result"] != "arrived":
        return moved
    current = g.observe(target)
    if current is None or not current["alive"]:
        return {"result": "live_target_lost"}
    await g.face(target)
    started = await g.attack(target)
    if spell_id is not None and started["result"] == "started":
        await g.cast(spell_id, None if self_cast else current)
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
        if attempt == 60:
            break
        if attempt >= 2 and corpse["alive"] and g.me["attacking"] is None:
            await g.face(corpse)
            await g.attack(corpse)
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
    moved = await g.move_to(p["x"], p["y"], p["z"])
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

Explore using only an observed position:
async def policy(g):
    for obj in g.nearby(80):
        p = obj.get("position")
        if p is not None:
            return await g.move_to(p["x"], p["y"], p["z"])
    return {"result": "no_observed_target"}

DEATH RECOVERY
- If g.me["dead"] is true, call g.release_spirit(), then g.corpse_query().
  Reclaim a nearby corpse with g.reclaim_corpse(). If the corpse is more than
  150 yards away or unavailable, move to a visible Spirit Healer and call
  g.spirit_heal(healer). Confirm g.me["dead"] is false, then move away from
  hostile mobs before questing.

POLICY CODE RULES
- async def policy(g): ... with every declared parameter after g.
- Allowed imports: bisect, collections, functools, heapq, itertools, json,
  math, random, re, statistics. Import explicitly when used. No file, network,
  process, reflection or client-object access.
- Keep policies short and syntactically complete. Close every bracket, quote
  and call. Avoid nested f-strings; plain strings and g.log(msg) are safer.
- g.nearby, g.nearest and g.journal are synchronous. API actions and g.sleep
  are async. Never write await g.nearby(...).
- Use only observed GUIDs, positions and object dictionaries. Return plain data.
- If the world is still loading, await g.sleep(0.5) and observe again for a
  bounded number of attempts.

Act from this client's observations, keep the character safe, check action
results, and make one useful step per policy.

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
  }
}

DIAGNOSIS PROCEDURE (use the first applicable case)
1. A quest in situation.active_quests is complete: name its quest id and turn-in NPC/route.
2. An incomplete active quest has a visible matching target: name that target and interaction.
3. An incomplete active quest has a prior sighting or a direction/landmark in its objective
   or directions: follow it with bounded movement and observation until the target or a new
   landmark/subzone appears.
4. An incomplete active quest has no observed target: name which nearby/observed creature or
   place can supply it; never repeat talk_to on an NPC that only re-offers accepted quests.
5. No active quests but a yellow_exclamation giver is visible: name it, then talk_to and
   accept a new offer.
6. No active quests and no visible giver: use map_view, quest text and memories to choose an
   observed road, landmark or direction toward the next settlement/area, then seek quest givers.
Name the concrete quest id, NPC, landmark or observation in next_test. Avoid vague "check" or
"see if" steps.

REASONING RULES
- Start from situation, observed_feedback, current_state and map_view. They are
  the current truth. episode_history records past attempts, not a template to
  copy; if it repeats an action that current_state proves impossible, choose a
  different next_test and strategy.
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
  exhausted.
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
  "durable lesson". Use [] if nothing is new.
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
    visibility_refresh_radius_yards: float = 8.0
    visibility_refresh_no_progress_runs: int = 2
    visibility_refresh_cooldown: float = 300.0
    stuck_no_progress_runs: int = 4
    stuck_repeated_policy_runs: int = 3
    objective_stall_runs: int = 6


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
    revises_turn: int | None = None


@dataclass(frozen=True)
class LongTermReflection:
    summary: str
    diagnosis: str = ""
    next_test: str = ""
    memory_updates: tuple[MemoryUpdate, ...] = ()
    strategy: dict | None = None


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
        raise DecisionError("revise_policy edits did not change the source")
    return source


def parse_decision(text: str, *, last_policy: dict | None = None) -> AgentDecision:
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

    if action == "inspect_policy":
        offset = data.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise DecisionError("inspect_policy offset must be a nonnegative integer")
        return AgentDecision(action="inspect_policy", query={"offset": offset})

    if action == "finish":
        return AgentDecision(action="finish", summary=str(data.get("summary", ""))[:2000])

    if action not in ("run_policy", "run_skill", "revise_policy"):
        raise DecisionError(
            "action must be query_journal, inspect_policy, inspect_skill, "
            "run_policy, revise_policy, run_skill or finish"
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
        revises_turn=revises_turn,
    )


def parse_long_term_reflection(
    text: str, *, max_memory_updates: int = 12
) -> AgentDecision | LongTermReflection:
    """Parse one reflection model reply without allowing it to execute a policy."""
    data = extract_json_object(text)
    action = data.get("action")
    if action in ("query_journal", "inspect_skill"):
        return parse_decision(text)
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

    return LongTermReflection(
        summary=summary,
        diagnosis=diagnosis.strip()[:1000] or summary,
        next_test=next_test.strip()[:600],
        memory_updates=tuple(updates),
        strategy=strategy,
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
    return (report.get("progress") or {}).get("changed") is True and not (
        isinstance(result, dict)
        and (result.get("result") in ("failed", "no_path") or result.get("kind") == "offer_reward")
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
        entries.append(detail)
    if entries:
        return " Active quests already in g.quest_log: " + "; ".join(entries) + "."
    ids = sorted(int(quest_id) for quest_id in (active_quest_ids or set()))
    if ids:
        return f" Active quest ids already in g.quest_log: {ids}."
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
    result = report.get("result")
    if isinstance(result, dict) and result.get("kind") == "offer_reward":
        notes.append(
            "The policy stopped at a reward offer. The response has result='opened' and "
            "kind='offer_reward'. Call choose_reward with the offered quest id and choice index."
        )
    result_text = json.dumps(result, ensure_ascii=False, default=str).lower()
    progress = report.get("progress")
    changed = bool(progress.get("changed")) if isinstance(progress, dict) else False
    if isinstance(result, dict):
        code = str(result.get("result") or "").lower()
        reason = str(result.get("reason") or "").lower()
        if code.endswith("still_alive") or code == "target_alive":
            notes.append(
                "The policy returned while its target was still alive. g.attack only starts "
                "combat; continue observing/acting until the target dies or combat ends, and do "
                "one final g.observe before declaring failure."
            )
        if code == "no_lootable_corpse_observed" or reason == "no_lootable_corpse_observed":
            notes.append(
                "No lootable corpse was observed after combat. Verify whether the target actually "
                "died and refresh its observed state; if it is alive, continue combat instead of "
                "waiting only for a corpse. Low-level kills can outlast a short fixed wait loop, "
                "so observe once more after the loop before returning failure."
            )
        if code in ("quest_not_found", "no_quest_found"):
            notes.append(
                "The dialog opened but no offered quest matched the policy's check. Inspect the "
                "returned dialog kind and offers for every branch; do not require "
                "kind='quest_details'. For quest_list use reply['quests'] and pass an observed "
                "offered quest_id to accept_quest."
            )
        if not changed and result.get("kind") in ("quest_details", "quest_list", "gossip"):
            offered = _quest_offer_ids(result)
            fresh = [quest_id for quest_id in offered if quest_id not in active_ids]
            if offered and not fresh:
                notes.append(
                    "The dialog only offered quests already in g.quest_log "
                    f"({offered}).{active_brief} Observing or talking again cannot accept them; advance or "
                    "turn in an active quest objective first, and move elsewhere only if no "
                    "active objective remains workable."
                )
            else:
                notes.append(
                    "The policy stopped after opening a quest dialog. Observing a dialog does "
                    "not accept an offered quest; if a quest_id or quests offer is present, "
                    "call accept_quest in the same policy when accepting is intended."
                )
        if not changed and code in ("no_new_quest", "no_new_quests"):
            offered = _quest_offer_ids(result)
            fresh = [quest_id for quest_id in offered if quest_id not in active_ids]
            if offered and not fresh:
                notes.append(
                    "The dialog only offered quests already in g.quest_log "
                    f"({offered}).{active_brief} Do not retry accept_quest for them; advance or turn in an "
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
        if result.get("dialog_kind") in ("quest_details", "quest_list") and not changed:
            notes.append(
                "The policy observed a quest dialog without taking the next action. If accepting "
                "is intended, call accept_quest with the observed quest_id in the same policy."
            )
    if not changed and any(
        marker in result_text
        for marker in ("not_observed", "not found", "no_target", "not visible")
    ):
        notes.append(
            "The previous policy returned because its target was not currently visible, "
            "without changing position or game state. A visibility check cannot discover an "
            "out-of-view target by itself; this policy must move or use other observed state."
        )
    for failure in list(report.get("failed_actions") or [])[-3:]:
        if not isinstance(failure, dict):
            continue
        action = str(failure.get("action") or "")
        reason = str(failure.get("reason") or "")
        if action == "loot" and reason in ("didnt_kill", "target_alive"):
            notes.append(
                "The target was not dead when loot was requested. Use g.observe(target) to "
                "refresh the same target and check lootable before opening its loot."
            )
        elif action == "attack" and reason in ("server_rejected", "target_dead"):
            notes.append(
                "After an attack rejection, select a live target with alive=True. After moving, "
                "refresh it with g.observe(target) and face its current position before attacking."
            )
        elif reason in ("no_path", "end is off the mesh"):
            notes.append(
                "The client rejected the destination as unreachable. Choose a position from a "
                "currently observed object or a remembered client-observed location."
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
    if report.get("reason") == "timeout" and not changed:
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
    stuck = repeated_policy or no_progress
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
    if max_failures > 0:
        raw_failures = raw_failures[-max_failures:]
    else:
        raw_failures = []
    for failure in raw_failures:
        if isinstance(failure, dict):
            failures.append(
                {
                    "action": _clip_text(failure.get("action", ""), 64),
                    "reason": _clip_text(failure.get("reason", ""), 160),
                }
            )
    raw_logs = list(report.get("logs") or [])
    if max_logs > 0:
        raw_logs = raw_logs[-max_logs:]
    else:
        raw_logs = []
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
        if isinstance((counts or {}).get(kind), (int, float))
    ]
    ordered.extend(
        (kind, count)
        for kind, count in (counts or {}).items()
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
    inventory = client_state.get("inventory") or []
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
        },
        "quest_log": client_state.get("quest_log") or {},
        "visible_quest_givers": client_state.get("visible_quest_givers") or [],
        "current_quest_offers": client_state.get("current_quest_offers") or [],
        "dialog": client_state.get("dialog"),
        "nearby": compact_nearby,
        "inventory": [
            {key: item.get(key) for key in ("entry", "type", "count") if key in item}
            for item in inventory[:30]
            if isinstance(item, dict)
        ],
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


def summarize_situation(
    client_state: dict,
    active_quests: list[dict],
    quest_details: dict,
    map_view: dict,
    episodes: list[dict],
) -> dict:
    """Summarize observed goal/map evidence without prescribing a route or target."""
    nearby = client_state.get("nearby") or []
    zone = map_view.get("zone_map") or {}
    world = map_view.get("world_map") or {}
    zone_sightings = zone.get("quest_sightings") or []
    active_quest_ids = {
        int(quest["quest_id"])
        for quest in active_quests
        if isinstance(quest, dict) and isinstance(quest.get("quest_id"), int)
    }
    quest_summaries = []
    for quest in active_quests[:10]:
        quest_id = str(quest.get("quest_id"))
        details = quest_details.get(quest_id) or {}
        target_entries = {
            target.get("creature_id")
            for target in quest.get("kill_targets") or []
            if isinstance(target, dict) and target.get("creature_id") is not None
        }
        target_names = set(quest.get("speak_with") or [])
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
                "counts": quest.get("counts") or [],
                "directions": _clip_text(
                    details.get("details") or quest.get("directions") or "", 800
                ),
                "speak_with": quest.get("speak_with") or [],
                "kill_targets": quest.get("kill_targets") or [],
                "item_targets": quest.get("item_targets") or [],
                "visible_matches": matching[:6],
                "prior_sightings": sightings[:4],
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
        "visible_quest_givers": visible_givers,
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
                "counts": counts,
                "complete": bool(status.get("complete")),
                "speak_with": target.get("speak_with", [])[:5],
                "kill_targets": target.get("kill_targets", [])[:4],
                "item_targets": target.get("item_targets", [])[:4],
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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not goal.strip():
            raise ValueError("an agent goal is required")
        self.client = client
        self.api = GameAPI(client, last_quest_giver=lambda: memory.last_quest_giver)
        self.backend = backend
        self.memory = memory
        self.goal = goal
        self.limits = limits or AgentLimits()
        self._clock = clock
        interval = self.limits.long_term_reasoning_interval
        self._next_long_term_reasoning_at = (
            math.inf if interval is None or interval <= 0 else clock() + interval
        )
        self.memory.ensure_goal(goal)
        episodes = self.memory.recent_episodes(1)
        self.last_report: dict | None = episodes[-1]["report"] if episodes else None
        self._last_policy_source: str | None = None
        self._attack_wake_ready_at = 0.0
        self._visibility_refresh_ready_at = 0.0
        self._set_activity("starting")

    def _long_term_reasoning_due(self) -> bool:
        if self._clock() < self._next_long_term_reasoning_at:
            return False
        if self.client.dead:
            return False
        return not (
            isinstance(self.last_report, dict)
            and self.last_report.get("reason") == "interrupted"
        )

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
        mails = sorted(
            self.api.mails.values(),
            key=lambda letter: letter.get("t", 0) if isinstance(letter, dict) else 0,
        )[-5:]
        return {
            "me": me,
            "spatial": self.api.spatial,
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
        self._remember_journal_locations()
        active_quests = active_quest_summaries(client_state)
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
            if names:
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
        late_progress = _event_progress_changes(events)
        if late_progress:
            self.memory.augment_latest_episode_progress(late_progress)
        episode_history = self.memory.recent_episodes(
            max(1, self.limits.episode_context, self.limits.objective_stall_runs)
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
        stuck = analyze_stuck_episodes(
            episode_history,
            no_progress_runs=self.limits.stuck_no_progress_runs,
            repeated_policy_runs=self.limits.stuck_repeated_policy_runs,
            objective_stall_runs=self.limits.objective_stall_runs,
            fallback_intent=self.memory.strategy.get("intent", ""),
            active_objective=bool(active_quests),
        )
        memories = _bounded_memory_context(
            self.memory.recent_memories(self.limits.memory_context * 3),
            limit=self.limits.memory_context,
            chars=self.limits.memory_chars,
        )
        long_term_memories = _bounded_memory_context(
            self.memory.long_term_memories(self.limits.long_term_memory_context * 3),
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
            for skill in self.memory.list_skills(self.limits.skill_context)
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
        situation = summarize_situation(
            client_state, active_quests, quest_details, full_map_view, episode_history
        )
        map_view = _compact_model_map_view(full_map_view)
        last_policy_info = None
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
            if source and (
                stuck.get("stuck")
                or stuck.get("objective_stalled")
                or "edit's old text" in model_error
                or "revise_policy" in model_error
            ):
                last_policy_info["source"] = _clip_text(
                    source, self.limits.last_policy_context_chars
                )
                last_policy_info["source_truncated"] = (
                    len(source) > self.limits.last_policy_context_chars
                )
        context = {
            "goal": self.goal,
            "turn": self.memory.turn + 1,
            "character": self.client.character.name if self.client.character is not None else None,
            "situation": situation,
            "last_reflection": self._recent_reflection_context(),
            "active_quests": active_quests,
            "strategy": self.memory.strategy,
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
        return context, since, until, summary

    async def _long_term_context(
        self,
    ) -> tuple[dict, float, float, dict, list[dict], dict]:
        """Build a bounded, long-horizon view for periodic reflection."""
        client_state = await self._client_state()
        self._remember_journal_locations()
        active_quests = active_quest_summaries(client_state)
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
            if names:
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

        raw_episodes = self.memory.recent_episodes(
            max(1, self.limits.long_term_reasoning_episodes)
        )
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

        stuck = analyze_stuck_episodes(
            raw_episodes,
            no_progress_runs=self.limits.stuck_no_progress_runs,
            repeated_policy_runs=self.limits.stuck_repeated_policy_runs,
            objective_stall_runs=self.limits.objective_stall_runs,
            fallback_intent=self.memory.strategy.get("intent", ""),
            active_objective=bool(active_quests),
        )
        memories = _bounded_memory_context(
            self.memory.recent_memories(self.limits.long_term_reasoning_memories * 3),
            limit=self.limits.long_term_reasoning_memories,
            chars=self.limits.long_term_reasoning_memory_chars,
        )
        long_term_memories = _bounded_memory_context(
            self.memory.long_term_memories(
                self.limits.long_term_reasoning_long_term_memories * 3
            ),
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
            for skill in self.memory.list_skills(self.limits.long_term_reasoning_skills)
        ]
        skills = [skill for skill in skills if skill.get("last_reason") != "invalid_source"]
        map_view = build_map_view(
            client_state, route=route, data_dir=self.client.settings.data_dir
        )
        quest_details = _active_quest_details(client_state, active_quests)
        situation = summarize_situation(
            client_state, active_quests, quest_details, map_view, raw_episodes
        )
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
        context = {
            "mode": "long_term_reasoning",
            "reason": "periodic long-term reasoning; gameplay is paused",
            "goal": self.goal,
            "turn": self.memory.turn + 1,
            "character": self.client.character.name if self.client.character is not None else None,
            "situation": situation,
            "observed_feedback": observed_feedback,
            "current_state": _reflection_current_state(client_state),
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
        context["reflection_focus"] = (
            "Base the reflection on current situation, observed_feedback and current_state; "
            "treat episode_history as past evidence, not a plan to copy. Reconcile accepted "
            "quests with dialog offers, name the concrete client-grounded blocker, and set "
            "next_test to one observable change for the next normal turn. If local questing "
            "is complete or points to another settlement or road, test a map- and "
            "quest-text-grounded travel step. Save the reflection now if the context is "
            "sufficient."
        )
        reflection_content = self._model_content(
            context,
            client_state,
            minimap_note="The attached maps use only this client's observations.",
            map_route=map_route,
            overview_maps=True,
        )
        messages = [
            {
                "role": "system",
                "content": long_term_reasoning_prompt(max_turns=max_turns),
            },
            {
                "role": "user",
                "content": reflection_content,
            },
        ]
        for model_turn in range(1, max_turns + 1):
            reply = await self.backend.complete(messages)
            if reply.finish_reason == "length":
                raise DecisionError(
                    "long-term reasoning reply hit the output token limit. Return a shorter "
                    "JSON object with every bracket and quote closed."
                )
            try:
                parsed = parse_long_term_reflection(
                    reply.content,
                    max_memory_updates=self.limits.long_term_reasoning_memory_updates,
                )
            except DecisionError as exc:
                raise DecisionError(
                    _clip_text(f"{exc}; raw reply: {reply.content}", 900)
                ) from exc
            if isinstance(parsed, LongTermReflection):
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

    async def _model_exchange(self) -> _Exchange:
        context, since, until, summary = await self._context()
        episodes = self.memory.recent_episodes(1)
        previous = episodes[-1] if episodes else None
        system = system_prompt()
        client_state = context.get("client_state") or {}
        me = client_state.get("me") or {}
        dead = me.get("dead") is True
        stuck = context.get("stuck_analysis") or {}
        situation = context.get("situation") or {}
        last_report = context.get("last_policy_report") or {}
        active_objectives = [
            {
                key: quest.get(key)
                for key in (
                    "quest_id",
                    "title",
                    "complete",
                    "objective_text",
                    "objective_lines",
                    "counts",
                )
            }
            | {
                "visible_matches": len(quest.get("visible_matches") or []),
                "prior_sightings": len(quest.get("prior_sightings") or []),
            }
            for quest in (situation.get("active_quests") or [])[:3]
        ]
        feedback = {}
        if (stuck.get("stuck") or stuck.get("objective_stalled")) and not dead:
            feedback.update(
                {
                    "last_intent": stuck.get("last_intent", ""),
                    "last_report": stuck.get("last_report", ""),
                    "consecutive_no_progress": stuck.get("consecutive_no_progress", 0),
                    "repeated_policy": stuck.get("repeated_policy", False),
                    "objective_stalled": stuck.get("objective_stalled", False),
                    "objective_no_progress": stuck.get("objective_no_progress", 0),
                    "suggestions": stuck.get("suggestions", []),
                }
            )
            if situation.get("likely_blocker"):
                feedback["likely_blocker"] = situation["likely_blocker"]
            if active_objectives:
                feedback["active_quest_objectives"] = active_objectives
        if (
            active_objectives
            and not dead
            and (last_report.get("progress") or {}).get("changed") is False
        ):
            feedback.setdefault("active_quest_objectives", active_objectives)
            feedback.setdefault(
                "active_quest_ids_in_log",
                [quest["quest_id"] for quest in active_objectives],
            )
            feedback.setdefault(
                "quest_state_note",
                "These quests are already accepted in g.quest_log. Do not call accept_quest "
                "for these ids again; write a policy that advances or turns in one of their "
                "current objectives.",
            )
            if situation.get("likely_blocker"):
                feedback.setdefault("likely_blocker", situation["likely_blocker"])
        last_reflection = context.get("last_reflection")
        if (
            isinstance(last_reflection, dict)
            and not dead
            and (
                stuck.get("stuck")
                or stuck.get("objective_stalled")
                or last_reflection["turns_ago"] <= 2
            )
        ):
            feedback["reflection_followup"] = {
                "turns_ago": last_reflection.get("turns_ago"),
                "summary": _clip_text(last_reflection.get("summary", ""), 240),
                "diagnosis": _clip_text(last_reflection.get("diagnosis", ""), 200),
                "next_test": _clip_text(last_reflection.get("next_test", ""), 200),
            }
        if context.get("previous_model_error") and not dead:
            feedback["previous_model_error"] = context["previous_model_error"]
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
        if not dead and diagnosis:
            feedback["diagnosis"] = diagnosis
        previous_error = context.get("previous_model_error") or ""
        if not dead and "edit's old text must match" in previous_error:
            feedback["policy_revision_failure"] = (
                "The previous revise_policy was rejected because old text did not match. "
                "Use last_policy.source or inspect_policy to copy exact text, or write a fresh "
                "run_policy. Do not repeat the same edit."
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
                    "Inspect or revise that skill, or write a fresh run_policy using the current "
                    "API template; do not reuse it unchanged."
                ),
            }
        if feedback:
            counts = ((context.get("observations") or {}).get("summary") or {}).get("counts") or {}
            feedback["recent_action_counts"] = {
                kind: int(counts.get(kind, 0))
                for kind in ("attack_started", "cast_started", "loot_opened", "xp_gained")
                if counts.get(kind)
            } or {"attack_started": 0, "cast_started": 0, "loot_opened": 0}
            ranked_spells = [
                spell.get("name")
                for spell in me.get("spellbook", [])
                if isinstance(spell, dict)
                and spell.get("name")
                and str(spell.get("rank") or "").startswith("Rank")
            ]
            if ranked_spells:
                feedback["ranked_spells"] = ranked_spells[:12]
        if dead:
            current_map = me.get("map")
            last_giver = context.get("last_quest_giver")
            initial = context.get("initial_position")
            safe = None
            if (
                isinstance(last_giver, dict)
                and last_giver.get("available") is True
                and last_giver.get("map") == current_map
            ):
                safe = last_giver
            elif isinstance(initial, dict) and initial.get("map") == current_map:
                safe = initial
            policy_lines = [
                "async def policy(g):",
                "    if not g.me['dead']:",
                "        return {'result': 'alive'}",
                "    await g.release_spirit()",
                "    healer = g.nearest(name='Spirit Healer', radius=150)",
                "    corpse = await g.corpse_query()",
                "    if healer is not None and (",
                "        corpse.get('result') != 'found'",
                "        or corpse.get('distance_yards', 999) > 150",
                "    ):",
                "        p = healer['position']",
                "        moved = await g.move_to(p['x'], p['y'], p['z'])",
                "        if moved['result'] != 'arrived':",
                "            return moved",
                "        return await g.spirit_heal(healer)",
                "    if corpse.get('result') == 'found' and corpse.get('map') == g.me['map']:",
                "        moved = await g.move_to(corpse['x'], corpse['y'], corpse['z'])",
                "        if moved['result'] != 'arrived':",
                "            return moved",
                "        revived = await g.reclaim_corpse()",
                "        if revived.get('result') == 'resurrected':",
            ]
            if safe is not None:
                policy_lines.append(
                    f"            return await g.move_to({safe['x']}, {safe['y']}, {safe['z']})"
                )
            policy_lines.extend(
                [
                    "        return revived",
                    "    return corpse",
                ]
            )
            system += (
                "\n\nYOU ARE DEAD:\n"
                "Death recovery overrides every quest and exploration goal. Use this exact "
                "policy with timeout 120. It prefers a visible Spirit Healer when the corpse "
                "is distant, otherwise reclaims the corpse and retreats to the remembered "
                "safe location.\n" + "\n".join(policy_lines)
            )
        else:
            system += quest_guidance(context)
        if feedback:
            system += (
                "\n\nCURRENT HOST FEEDBACK (highest priority for this decision):\n"
                + json.dumps(feedback, ensure_ascii=False)
                + "\nCorrect the reported error explicitly. Use the suggestions and latest "
                "client observations to adapt."
            )
        content = self._model_content(context, client_state)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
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
                decision = parse_decision(reply.content, last_policy=previous)
            except DecisionError as exc:
                raise DecisionError(
                    _clip_text(f"{exc}; raw reply: {reply.content}", 900),
                    journal_until=until,
                ) from exc
            if decision.action not in ("query_journal", "inspect_skill", "inspect_policy"):
                return _Exchange(
                    until,
                    summary,
                    decision,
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
        watcher = _AttentionWatcher(
            self.client,
            self.limits,
            attack_wake_allowed=lambda: time.monotonic() >= self._attack_wake_ready_at,
        )
        try:
            run = await start_policy(
                self.api,
                policy_source,
                params=decision.params or {},
                limits=Limits(timeout=decision.timeout),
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
                    return report_task.result().as_dict()
                if watcher.reason in (
                    "this character was attacked",
                    "a nearby party member was attacked",
                ):
                    self._attack_wake_ready_at = time.monotonic() + self.limits.attack_wake_cooldown
                run.interrupt(watcher.reason)
                return (await report_task).as_dict()
            except asyncio.CancelledError:
                run.interrupt("the controller was cancelled")
                await run.wait()
                raise
            finally:
                self._set_activity("thinking", decision=decision)
                wake_task.cancel()
                await asyncio.gather(report_task, wake_task, return_exceptions=True)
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
                    },
                    model_turns=model_turns,
                    strategy=reflection.strategy,
                    strategy_updated=reflection.strategy is not None,
                    duration_seconds=duration_seconds,
                )
                memory_ids = self.memory.add_long_term_memories(
                    list(reflection.memory_updates)
                )
                self._schedule_next_long_term_reasoning()
                self.client.journal.record(
                    "long_term_reasoning",
                    turn=turn,
                    summary=_clip_text(reflection.summary, 600),
                    diagnosis=_clip_text(reflection.diagnosis, 400),
                    next_test=_clip_text(reflection.next_test, 400),
                    memory_updates=len(memory_ids),
                    strategy_updated=reflection.strategy is not None,
                    model_turns=model_turns,
                    duration_seconds=duration_seconds,
                )
                self._set_activity("thinking")
                continue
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
                executed_source = validated_skill.source

            policy_source = executed_source or decision.policy
            fingerprint = policy_fingerprint(decision, policy_source)
            turn = self.memory.save_strategy(
                intent=decision.intent,
                plan=list(decision.plan),
                expectation=decision.expectation,
                cursor=exchange.until,
            )
            self.memory.add_memories(list(decision.memory_updates))
            before = self._progress_snapshot()
            report = await self._run_policy(decision, source=executed_source)
            await self._settle_after_policy()
            report["progress"] = self._progress_delta(before, self._progress_snapshot())
            succeeded = _policy_succeeded(report)
            report["execution"] = {
                "params": decision.params or {},
                "timeout": decision.timeout,
                "skill": decision.skill_name,
                "saved_skill": (
                    decision.save_skill.name
                    if succeeded and decision.save_skill is not None
                    else None
                ),
                "revises_turn": decision.revises_turn,
            }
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
