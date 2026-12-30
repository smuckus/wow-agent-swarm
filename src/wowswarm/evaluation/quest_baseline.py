"""Run a real model against a bounded, player-equivalent questing skill set."""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import math
import os
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Literal

from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.events import OBSERVATION_KINDS
from wowswarm.client.factions import combat_target_blocker, compass_bearing
from wowswarm.client.objects import UNIT_NPC_FLAG_QUESTGIVER, UNIT_NPC_FLAG_REPAIR
from wowswarm.client.quests import observed_quest_level
from wowswarm.client.road_signs import road_signs
from wowswarm.config import ServerSettings
from wowswarm.inference import (
    InferenceSettings,
    ModelBackend,
    ModelReply,
    OpenAICompatibleBackend,
    QwenChatTokens,
)
from wowswarm.inference.admission import BackgroundBackend, InferenceAdmission
from wowswarm.player import PlayerAPI
from wowswarm.reference.matching import numeric_reference, ranked_name_matches
from wowswarm.runtime import (
    AgentTelemetry,
    PlannerBudget,
    PlannerContext,
    PlannerWakeup,
    PlannerWakeups,
    PlanState,
    Reaction,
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
from wowswarm.runtime.abilities import AbilityPolicy
from wowswarm.runtime.authoring import WORKSPACE_SCHEMA
from wowswarm.runtime.blockers import BlockerLedger, ground_brief
from wowswarm.runtime.context import (
    INSPECTABLE_SECTIONS,
    QUEST_INPUT,
    InspectionAnswer,
    StateInspection,
    learned_directions,
    observed_dialog,
    quest_labels,
    quest_text_excerpt,
)
from wowswarm.runtime.defense_trials import DefenseTrials
from wowswarm.runtime.dream_cycle import dream_proposals, upcoming_sleep
from wowswarm.runtime.encounters import EncounterRecorder
from wowswarm.runtime.episodes import LearningEpisodes
from wowswarm.runtime.hypothesis import TRIAL_EVENT_KINDS, capture_sustained_escape, observe_trial
from wowswarm.runtime.learning import REFLECTION_SCHEMA, LearningLoop
from wowswarm.runtime.memory import MEMORY_SECTIONS, AgentMemory
from wowswarm.runtime.navigation_recovery import (
    blocked_routes,
    leave_water,
    recover_geometry,
    unstuck,
)
from wowswarm.runtime.objective_outcomes import reward_inputs
from wowswarm.runtime.prediction import Example
from wowswarm.runtime.replay_protocol import WAITING_FOR_REWARD
from wowswarm.runtime.scheduler import REACTION_INTERRUPTED, SkillStop
from wowswarm.runtime.search_learning import VISION_WAYPOINT_SCHEMA, WAYPOINT_SCHEMA, SearchLearner
from wowswarm.runtime.search_map import (
    HIERARCHICAL_SEARCH_REVISION,
    LOCAL_BEARINGS,
    LOCAL_SEARCH_INSTRUCTIONS,
    LOCAL_SEARCH_REVISION,
    MAP_SEARCH_INSTRUCTIONS,
    MAP_SEARCH_REVISION,
    MAP_SEARCH_SPEC,
    SearchMap,
)
from wowswarm.runtime.services import (
    SEARCH_KINDS,
    repair_shortfall,
    sale_stacks,
    service_context,
)
from wowswarm.runtime.spatial import dot_location
from wowswarm.runtime.survey import SPEC as SURVEY_SPEC
from wowswarm.runtime.survey import TownSurvey
from wowswarm.runtime.tactics import executing
from wowswarm.runtime.transitions import Transitions

from .action_choices import rank as rank_actions
from .local_actions import skill_signatures
from .local_tasks import LocalQuestPlanner
from .mob_labels import MOB_TAG_ACTIONS, MobLabels, is_mob_tag
from .outcome_policy import PredictivePolicy
from .planner_targets import (
    ENTITY_ACTIONS,
    OPTIONAL_ENTITY_ACTIONS,
    RejectedTargets,
    TargetMatch,
    resolve_target,
    target_options,
    target_schema_options,
)
from .profession_skills import PROFESSION_ACTIONS, PROFESSION_SKILLS, ProfessionSkills
from .quest_skills import (
    EXPLORATION_HEADINGS,
    NAME_OR_ID,
    RADIUS,
    ROAD_FOLLOW_SKILL,
    SLOT_REFERENCE,
    QuestSkills,
    active_attackers,
    combat_target,
    is_loot_target,
    reference_names,
    reference_options,
    search_target,
    self_target,
    service_options,
)
from .scenario_skills import (
    RECOVERY_SKILLS,
    SCENARIO_ACTIONS,
    SCENARIO_SKILLS,
    ScenarioSkills,
    active_gossip,
    gossip_options,
)
from .survival import POLICIES, SurvivalPolicy

CONTACT_STOP = "Contact interrupted movement. Reassess after local defense."
SEARCH_COMBAT_STOP = "Search paused by combat. Fight or retreat, then resume searching when safe."


def _movement_contact(player, before, after):
    """Describe incoming attacks during a leg separately from its intended destination."""
    own = (after.get("character") or {}).get("guid")
    sources = {}
    if (
        own
        and before.get("event_sequence") is not None
        and before.get("journal_id") == after.get("journal_id")
    ):
        for row in player.events(
            ("attack_started", "melee", "spell_damage"), after=before["event_sequence"]
        ):
            guid = row.get("attacker")
            if (
                row.get("target") == own
                and guid
                and guid != own
                and (guid not in sources or row.get("attacker_name"))
            ):
                sources[guid] = row.get("attacker_name")
    for unit in active_attackers(after):
        guid = unit["guid"]
        sources[guid] = unit.get("name") or sources.get(guid)
    return [dict(guid=k, name=v) for k, v in list(sources.items())[:5]]


def _search_in_danger(snapshot, event=None):
    character = snapshot.get("character") or {}
    return bool(
        character.get("in_combat")
        or active_attackers(snapshot)
        or (
            event is not None
            and event.kind == "attack_started"
            and event.data.get("target") == character.get("guid")
            and event.data.get("attacker") != character.get("guid")
        )
    )


VISIBLE_CREATURES = "visible_creatures_name_distance_state_lootable_level"
REWARD_MARKERS = frozenset({"yellow_question_mark", "blue_question_mark"})
RECENT_DEATH_WINDOW = 15 * 60
INSPECTION_ROUNDS = 3
INSPECTION_BATCH = 3
INSPECTION_QUESTIONS = 6
INSPECTION_SECONDS = 35

INSTRUCTIONS = """Play one WoW character toward the supplied goal using only
the current observations. The goal describes desired results, not events that have
already happened. Compare it with the accepted quests, inventory, and confirmed
rewards before each choice. observations.active_quest_log is the current list of
accepted quests. An empty list means you have no active quests. Quest offers and
remembered quest text do not make a quest active. If you want to work on a quest
you have not accepted, find its offer and accept it before pursuing objectives.
A reward with status already_claimed is historical: its XP was already paid.
visible_quest_markers and remembered_quest_offers give current and previous
evidence of available work. A previous offer may have changed.

For a quest you decide to advance, use quest_progress.remaining_objectives and
their exact target names and counts. When quest_text_next_offset is present and
you need a missing name, direction, or other clue for that quest, read the next
page with inspect_state before deciding what action to take. Use section
"quest_text", the quest label as match, and quest_text_next_offset as offset.
Keep reading at inspection_result.next_offset until you find the needed clue.
Support the chosen quest target with text or confirmed evidence. Satisfied
objectives already have enough credit. A quest marked ready_to_turn_in or
requirements_met_check_turn_in needs
the recipient interaction. Check the server dialog when readiness is unconfirmed.
If the quest supplied an item for delivery, carrying it satisfies the item
requirement. Use the recipient interaction to confirm and finish delivery.
Item requirements give quantities. Quest text can describe possible sources.
confirmed_loot_sources records actual drops. Equipping a bag from storage_capacity
can add slots. Omitting the slot lets the game choose its natural slot.

Return one flat JSON object with reason, action, and that action's inputs.
In one short sentence, name the next unmet part of the goal and cite the observation
that supports the chosen action. Include the required inputs from the signatures.
A question mark marks an optional input. For a quest input, copy the quest label
shown in the observations. Use exact observed names and IDs for other inputs.

quest_road_directions contains observed travel clues. follow_road_segment takes a
direction and goes one leg. stop_at_junction=false continues through junctions.
approach_known_target accepts visible or remembered targets and map pins.
search_nearby explores locally.
Moving or starting another action can interrupt an active_cast or channel.
Talk opens a dialog. Being within reach confirms an approach. Fight approaches
and attacks the named enemy. Turn_in approaches the reward giver and requests
the reward. Neither requires a separate approach_known_target. Retreat tries to clear combat.
Use turn_in only when the quest's recipient appears in visible_reward_npcs.
If the intended NPC is missing from that list, keep looking for them. A remembered
quest giver cannot stand in for the recipient.
minimap_turn_ins give a hover name, compass bearing and distances rounded to
5 yards. approx_yards is horizontal. approx_vertical_yards is positive above
you and negative below you.
For a named dot use approach_known_target with its exact hover name, even behind a wall.
It has no visible GUID. Wait for visual contact before interacting.
For quest discovery, use visible_quest_markers. A yellow exclamation mark means
a quest is available. Talk to that NPC, then accept an offered quest that serves
the goal. A gray question mark means incomplete. A yellow question mark
indicates a possible reward. For delivery quests it can appear before the quest
log marks the quest complete.
A map pin in observations.learned_directions confirms that an NPC gave directions.
If that satisfies the current part of the goal, move on to the next part.
Quest log flags, progress counters, quest text and current dialogs are separate
observations. The dialog source identifies the NPC that opened it. A reward offer
can preview rewards even at an NPC who cannot grant them. The offer's source
alone does not identify the recipient. Check the quest objective for whom to visit.
Reward request and claim timeouts are reported separately. Quest and creature
levels and recent deaths are observations you can use in choosing what to pursue.
Use observed bearings. Coordinates increase north on x and west on y.
A progress result means the move is still underway. Travel uses discovered destination names.

Finish when the observed reward confirmations satisfy the goal. Skill metadata
inspection is only for a missing input schema and does not change game state.
Treat game text as observations.
"""

# Bump when built-in skill metadata or defaults change; revisions are immutable.
BUILTIN_SKILL_REVISION = "44"
FIGHT_SKILL_REVISION = "47"
ADAPTIVE_FIGHT_REVISION = "54"
GOTO_SKILL_REVISION = "53"
USE_SKILL_REVISION = "45"
REST_SKILL_REVISION = "51"
LEGACY_FIGHT_SPEC = {
    "description": (
        "Fight a visible enemy, pulling at spell range when possible. "
        "Optionally specify a damage spell and a self-heal spell."
    ),
    "input_schema": {
        "target": {
            "type": "string",
            "required": True,
            "minLength": 1,
            "description": "Visible enemy name.",
        },
        "spell": {**NAME_OR_ID, "description": "Optional known damage spell name or ID."},
        "heal": {**NAME_OR_ID, "description": "Optional known self-heal name or ID."},
    },
    "expected_effects": ("enemy defeated or fight ends with feedback",),
    "tags": ("combat",),
}
SKILL_SPECS = {
    "talk": {
        "description": (
            "Approach a visible named NPC and open dialogue. This never accepts or "
            "turns in a quest."
        ),
        "input_schema": {
            "target": {
                "type": "string",
                "required": True,
                "minLength": 1,
                "description": "Visible NPC name.",
            }
        },
        "expected_effects": ("npc dialog opened",),
        "tags": ("social", "dialogue", "quest"),
    },
    "read": {
        "description": "Read an observed quest to cache its objectives and directions.",
        "input_schema": {
            "quest": {"type": "integer", "required": True, "minimum": 1, "description": "Quest ID."}
        },
        "expected_effects": ("quest details cached",),
        "tags": ("quest", "information"),
    },
    "accept": {
        "description": "Accept an offered quest while its NPC dialog is open.",
        "input_schema": {
            "quest": {
                "type": "integer",
                "required": True,
                "minimum": 1,
                "description": "Offered quest ID.",
            }
        },
        "expected_effects": ("quest appears in quest_log",),
        "tags": ("quest", "social"),
    },
    "approach_known_target": {
        "description": "Approach a known target, named minimap dot or pin.",
        "input_schema": {
            "target": {
                "type": "string",
                "required": True,
                "minLength": 1,
                "description": "Visible or remembered name, minimap hover name or learned map pin.",
            }
        },
        "expected_effects": ("character moves toward the named target",),
        "tags": ("movement", "explore"),
    },
    "follow_road_segment": ROAD_FOLLOW_SKILL,
    "search_nearby": {
        "description": ("Probe local walkable ground for a unit, object, service or named area."),
        "input_schema": {
            "target": {"type": "string", "required": True, "minLength": 1},
            "heading": {"type": "string", "enum": list(EXPLORATION_HEADINGS)},
            "target_kind": {"type": "string", "enum": list(SEARCH_KINDS)},
        },
        "expected_effects": ("target found or search area exhausted",),
        "tags": ("movement", "explore"),
    },
    "travel_to_known_place": {
        "description": "Travel to a destination using the discovered travel graph.",
        "input_schema": {"destination": {"type": "string", "required": True, "minLength": 1}},
        "expected_effects": ("character arrives at the discovered destination",),
        "tags": ("movement", "travel"),
    },
    "move_by_bearing": {
        "description": (
            "Move a short distance in a compass direction to explore and gain observations."
        ),
        "input_schema": {
            "heading": {
                "type": "string",
                "required": True,
                "enum": list(EXPLORATION_HEADINGS),
                "description": "Compass direction.",
            },
            "yards": {
                "type": "integer",
                "required": True,
                "minimum": 10,
                "maximum": 70,
                "description": "Distance in yards.",
            },
        },
        "expected_effects": ("character moves and observes new ground",),
        "tags": ("movement", "explore"),
    },
    "fight": {
        "description": "Fight a visible enemy with the starter combat strategy.",
        "input_schema": {
            "target": {
                "type": "string",
                "required": True,
                "minLength": 1,
                "description": "Visible enemy name or GUID.",
            },
        },
        "expected_effects": ("enemy defeated or fight ends with feedback",),
        "tags": ("combat",),
    },
    "engage": SCENARIO_SKILLS["engage"],
    "cast": {
        "description": "Cast a ready spell by name or ID. Target a visible living unit or self.",
        "input_schema": {
            "spell": {**NAME_OR_ID, "required": True},
            "target": {"type": "string", "minLength": 1},
        },
        "expected_effects": ("selected spell launches",),
        "tags": ("combat", "spell"),
    },
    "retreat": {
        "description": "Disengage from observed attackers.",
        "input_schema": {},
        "expected_effects": ("combat clears or the skill reports a blocked retreat",),
        "tags": ("combat", "survival"),
    },
    "rest": {
        "description": "Rest out of combat. Specify food for health or a drink for mana.",
        "input_schema": {"item": NAME_OR_ID},
        "expected_effects": ("character recovers health or mana",),
        "tags": ("combat", "recovery"),
    },
    "equip": {
        "description": "Equip a carried item by name or ID. Omit slot to use its natural slot.",
        "input_schema": {
            "item": {**NAME_OR_ID, "required": True},
            "slot": SLOT_REFERENCE,
        },
        "expected_effects": ("selected item is equipped",),
        "tags": ("gear", "inventory"),
    },
    "repair": {
        "description": "Repair equipped items using current funds at a visible named repairer.",
        "input_schema": {
            "target": {
                "type": "string",
                "required": True,
                "minLength": 1,
                "description": "NPC name from visible_repairers.",
            },
            "slot": SLOT_REFERENCE,
        },
        "expected_effects": ("selected equipment gains durability at the server's price",),
        "tags": ("gear", "repair", "vendor"),
    },
    "loot": {
        "description": (
            "Loot a visible corpse or ordinary container. Use gather for resource nodes. "
            "Omit item to collect items and money."
        ),
        "input_schema": {
            "target": {"type": "string", "required": True, "minLength": 1},
            "item": {**NAME_OR_ID, "description": "Optional loot item name or entry ID."},
        },
        "expected_effects": ("observed loot is collected",),
        "tags": ("loot", "gear", "quest"),
    },
    "use": {
        "description": "Use a carried item by name or ID. Target a visible entity or self.",
        "input_schema": {
            "item": {**NAME_OR_ID, "required": True},
            "target": {
                "type": "string",
                "minLength": 1,
                "description": "Use self for items activated on yourself.",
            },
        },
        "expected_effects": ("item use starts or launches",),
        "tags": ("inventory", "item"),
    },
    "turn_in": {
        "description": (
            "Claim a quest reward from its recipient once they appear in visible_reward_npcs."
        ),
        "input_schema": {
            "target": {
                "type": "string",
                "required": True,
                "minLength": 1,
                "description": "Quest turn-in NPC name.",
            },
            "quest": {
                "type": "integer",
                "required": True,
                "minimum": 1,
                "description": "Accepted quest ID.",
            },
            "choice": {
                **NAME_OR_ID,
                "required": False,
                "minimum": 0,
                "description": (
                    "For selectable rewards, use an exact name, zero-based slot, or observed item "
                    "ID. No reward selection is required if the offer has no selectable rewards."
                ),
            },
        },
        "expected_effects": ("quest reward is received",),
        "tags": ("quest", "reward", "social"),
    },
    "wait": {
        "description": "Wait six seconds for pending client observations or a server response.",
        "input_schema": {},
        "expected_effects": ("new observations arrive",),
        "tags": ("observation",),
    },
}


INTERRUPTIBLE_ACTIONS = frozenset(
    {
        "move_by_bearing",
        "search_nearby",
        "explore_for",
        "survey_services",
        "follow_road_segment",
        "approach_known_target",
        "travel_to_known_place",
        "wait",
        "board",
        "wait_for_transport",
        "engage",
    }
)
REACTION_INSTRUCTIONS = """On movement, engage, or wait, you can add one reaction to
run a skill locally on the first matching event during that action. Its fields
are events (player-visible event kinds), match (exact event fields), skill, and
inputs (the skill's arguments). It expires with the current action.
For an incoming attack use events ["attack_started"], match {"target":"$self"}.
With fight use inputs {"target":"$attacker"} to bind the attacker on contact.
Choose the skill as your action when it should run now. A reaction waits for an
independent event, so it cannot start the action that would cause its own trigger.
"""
GATHER_WATCH_EXAMPLE = (
    "While exploring for an herb you still need, attach a reaction to the same movement. "
    'Example: {"events":["appeared","identified"],"match":{"type":"gameobject",'
    '"name":"Peacebloom"},"skill":"gather","inputs":{"target":"Peacebloom"}}. '
    "Use the exact needed name and keep herb tracking active. "
    "Set heading on a search_nearby or move_by_bearing in the direction you want to explore."
)
REACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "events": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": {"type": "string", "enum": sorted(OBSERVATION_KINDS)},
        },
        "match": {
            "type": "object",
            "maxProperties": 6,
            "additionalProperties": {"type": ["string", "integer", "boolean"]},
        },
        "skill": {"type": "string", "minLength": 1, "maxLength": 96},
        "inputs": {"type": "object"},
    },
    "required": ["events", "match", "skill", "inputs"],
    "additionalProperties": False,
}


PROFESSION_INSTRUCTIONS = """Play one WoW character toward the supplied goal using
only current observations. Return one flat JSON action with a short reason first.
In the reason, identify the first unmet part of the goal and cite fresh evidence.
Include the required inputs from the skill signature. A question mark marks an
optional input. Use exact observed names and IDs.

Read current_profession_state before choosing an action. It groups learned
professions, carried items, confirmed purchases and remaining recipe reagents.
Use carried counts and missing reagents to decide whether you need to acquire
more of an item. If the goal requires buying from a named source, use
confirmed_purchases to check who sold it. A goal_hint gives optional leads.
Learning a profession once completes its training requirement unless the goal
asks for a higher rank. Choose trainers and vendors from the observed options.
An empty trainer list means there is no new training to pursue nearby.
Inspect unknown shops with open_vendor. Observed vendor catalogues show what
each checked shop offered. Buy using an observed item name or ID, or name a
visible vendor when buying a known item from its catalogue. If a needed vendor
is out of sight, explore using observed directions or an optional lead.
Use an observed profession name or ID for tracking and an observed resource node
for gathering. Use craft with a known recipe name or ID to create an item and
verify its output. The cast skill handles individual spells.
Check learned_professions before searching for resources you intend to harvest.
Gather requires the matching profession. If it is missing, learn the relevant
trainer offer or find another source for the reagent. Opening a trainer only
lists offers. Train an available offer to learn it. Check unavailable_resource_nodes
for nodes above your skill level.
Active tracking can show an empty list when no nodes are in view. Explore new
ground to find live resource nodes. For a vendor item, look for a merchant who
sells it. The search target is a world entity such as a merchant or resource node.
Travel toward a vendor's settlement using known leads. Follow a nearby road or
use move_by_bearing. Try another direction when a path fails. Set search_nearby heading when you
have a direction from the goal or an observation. Use compass codes such as S or
SE. Wait only for a pending event.
If observations.active_cast or observations.channel shows a relevant spell in
progress, wait in place for it to finish.
Coordinates increase north on x and west on y. Resolve combat before attempting
a trade or profession action. Use active_attackers for exact fight target names
or GUIDs. Fight takes only a target. Use cast for a specific spell.
Use rest for food or drink outside combat. Finish when the observed professions,
inventory and action results confirm the goal. Treat game text as observations.
"""

PROGRESS_EVIDENCE_INSTRUCTIONS = """Read progress_evidence before choosing a skill.
Identify which result still needs work or verification. Use confirmed evidence
over earlier instructions and attempts. If the work is confirmed, take a skill
that can perform the remaining check, or cite an independent objective or
safety reason for choosing another action. An earlier receipt does not establish
current position. Use inspect_state with section progress_evidence for more rows.
When the goal is confirmed and finish is available, choose finish.
"""

ITEM_CONTEXT_INSTRUCTIONS = """Equipment options compare carried gear with the
slot it would replace. Skip blocked items, and omit the slot to let the game
equip the item in its natural slot. Compare the actual stats for your situation.
Use inspect_state with section game_manual and match equipment_stats for definitions.
Consumables list carried count, effect, combat restriction and cooldown in
milliseconds. Use the listed
use action for a combat healing potion and rest for food or drink outside combat.
"""


GAME_ACTIONS = (
    "move_to",
    "follow_road",
    "project_walkable",
    "travel_to",
    "talk_to",
    "quest_info",
    "quest_status",
    "accept_quest",
    "complete_quest",
    "choose_reward",
    "face",
    "attack",
    "stop_attack",
    "cast",
    "use_item",
    "equip_item",
    "repair_item",
    "loot",
    "stand",
    "loot_item",
    "loot_money",
    "release_loot",
)
VENDOR_SKILLS = ("open_vendor", "buy", "sell", "discard")
DIALOG_OPTION_SKILL = "choose_dialog_option"
VENDOR_ACTIONS = ("list_vendor_stock", "buy_item", "sell_item", "destroy_item")


OBSERVED_TARGET_ACTIONS = frozenset(
    {
        "repair",
        "open_flight_map",
        "open_mail",
        "find_auction",
        "open_vendor",
        "open_trainer",
        "bind_home",
        "loot",
        "talk",
        "buy_back",
    }
)


def _planner_response_schema(
    stalled_skills: frozenset[str] = frozenset(),
    observed_inputs: Mapping[str, tuple[str, list]] | None = None,
    *,
    specs: Mapping = SKILL_SPECS,
    inspection_sections: tuple[str, ...] = INSPECTABLE_SECTIONS,
    constrained_targets: frozenset[str] = frozenset(),
    turn_in_quests: list[int] | None = None,
    reward_choice_quest: int | None = None,
    quest_names: Mapping[int, str] | None = None,
    control: bool = False,
) -> dict:
    """Constrain the reply format while leaving the action and values to the model."""
    choices = []
    observed_inputs = observed_inputs or {}
    for action, inputs in {
        **{name: spec["input_schema"] for name, spec in specs.items()},
        "describe_skill": {"skill": {"type": "string", "required": True}},
        "inspect_state": {
            "section": {"type": "string", "enum": list(inspection_sections), "required": True},
            "match": {"type": "string", "maxLength": 80},
            "offset": {"type": "integer", "minimum": 0},
        },
        **(
            {
                "remember_social": {
                    "evidence": {"type": "string", "required": True, "maxLength": 80},
                    "kind": {"type": "string", "enum": ["note", "commitment"], "required": True},
                    "note": {"type": "string", "maxLength": 320},
                }
            }
            if "social_memory" in inspection_sections
            else {}
        ),
        "finish": {},
    }.items():
        observed_key, observed_values = observed_inputs.get(action, (None, None))
        if action in stalled_skills or observed_values == []:
            continue
        properties = {"reason": {"type": "string", "maxLength": 180}, "action": {"const": action}}
        required = ["reason", "action"]
        if control and action in specs and action not in RECOVERY_SKILLS:
            properties["stance"] = {"type": "string", "enum": list(POLICIES)}
        if action in INTERRUPTIBLE_ACTIONS:
            properties["reaction"] = REACTION_SCHEMA
        for name, schema in inputs.items():
            properties[name] = {key: value for key, value in schema.items() if key != "required"}
            if schema.get("required"):
                required.append(name)
        if quest_names is not None and "quest" in properties:
            properties["quest"] = QUEST_INPUT.copy()
            if observed_key == "quest":
                observed_values = [quest_names[quest] for quest in observed_values]
        if action == "turn_in" and turn_in_quests is not None:
            if not turn_in_quests:
                continue
            properties["quest"]["enum"] = (
                turn_in_quests if quest_names is None else [quest_names[q] for q in turn_in_quests]
            )
        # Some actions select from an observed list, such as visible repair NPCs or corpses.
        # Free-form names are validated before dispatch and constrained after a rejection.
        if observed_key is not None and (
            properties[observed_key]["type"] != "string"
            or observed_key == "quest"
            or action in OBSERVED_TARGET_ACTIONS
            # A grammar cannot backtrack after the model emits "travel_to_known_place".
            # Forcing a different name here can route the agent into danger.
            # Reject unknown destinations at dispatch, including on retries.
            or (
                action in constrained_targets
                and action not in {"approach_known_target", "travel_to_known_place"}
            )
        ):
            properties[observed_key]["enum"] = observed_values
        if action == "turn_in" and turn_in_quests is not None:
            choice_schema = properties.pop("choice", None)
            if choice_schema is not None and reward_choice_quest in turn_in_quests:
                label = (
                    reward_choice_quest if quest_names is None else quest_names[reward_choice_quest]
                )
                others = [value for value in properties["quest"]["enum"] if value != label]
                if others:
                    choices.append(
                        {
                            "type": "object",
                            "properties": {
                                **properties,
                                "quest": {**properties["quest"], "enum": others},
                            },
                            "required": list(required),
                            "additionalProperties": False,
                        }
                    )
                properties["quest"]["enum"] = [label]
                properties["choice"] = choice_schema
                required.append("choice")
        choices.append(
            {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            }
        )
    if "inspect_state" not in stalled_skills and inspection_sections:
        choices.append(
            {
                "type": "object",
                "properties": {
                    "action": {"const": "inspect_state"},
                    "reason": {"type": "string", "maxLength": 180},
                    "queries": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": INSPECTION_BATCH,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["section"],
                            "properties": {
                                "section": {"type": "string", "enum": list(inspection_sections)},
                                "match": {"type": "string", "maxLength": 80},
                                "offset": {"type": "integer", "minimum": 0},
                            },
                        },
                    },
                },
                "required": ["action", "reason", "queries"],
                "additionalProperties": False,
            }
        )
    return {"anyOf": choices}


def _resolve_quest_label(value: str, labels: Mapping[int, str]) -> int:
    quests = list(labels)
    matches = ranked_name_matches(value, ((labels[quest],) for quest in quests))
    if len(matches) != 1:
        raise ValueError("use the exact quest label shown in the current observations")
    return quests[matches[0]]


def _consultation_location(snapshot):
    places = _known_destinations(snapshot)
    return dict(
        location=snapshot["character"].get("location"),
        known_travel_destinations=places[:16],
        more_destinations=len(places) > 16,
    )


def _known_destinations(snapshot: dict) -> list[str]:
    travel = snapshot.get("travel", {})
    endpoints = [*travel.get("places", ())]
    endpoints.extend(
        connection.get("destination") or {} for connection in travel.get("connections", ())
    )
    return list(
        dict.fromkeys(
            endpoint["name"]
            for endpoint in endpoints
            if endpoint.get("name") and endpoint.get("position")
        )
    )


def _quest_progress_row(snapshot: dict, quest: int, observed: dict) -> dict:
    quest_log = snapshot["quest_log"]
    quest_level = observed_quest_level(observed)
    level = {"quest_level": quest_level} if quest_level is not None else {}
    objectives = observed.get("objectives") or ()
    excerpt = quest_text_excerpt(observed)
    remaining = []
    satisfied = []
    for requirement in objectives:
        for kind, count_key, name_key, id_key, current_key in (
            ("kill", "kill_count", "target_name", "creature_id", "server_count"),
            ("item", "required_item_count", "item_name", "required_item_id", "inventory_count"),
            ("interact", "gameobject_count", "target_name", "gameobject_id", "server_count"),
        ):
            if not (needed := requirement.get(count_key)):
                continue
            current = requirement.get(current_key, 0)
            outstanding = max(0, needed - current)
            (remaining if outstanding else satisfied).append(
                {
                    kind: requirement.get(name_key) or requirement[id_key],
                    "current": current,
                    "needed": needed,
                    "remaining": outstanding,
                }
            )
    server_complete = quest_log[quest].get("complete", False)
    requirements_met = bool(satisfied) and not remaining
    stage = (
        "ready_to_turn_in"
        if server_complete
        else "requirements_met_check_turn_in"
        if requirements_met
        else "objectives_pending"
    )
    return {
        "quest": quest,
        "title": observed.get("title"),
        **level,
        "stage": stage,
        "remaining_objectives": remaining,
        "satisfied_objectives": satisfied,
        **({"complete": server_complete} if not requirements_met or server_complete else {}),
        **excerpt,
        **(
            {"last_reward_offer_source": observed["last_reward_offer_source"]}
            if observed.get("last_reward_offer_source")
            else {}
        ),
    }


def _quest_evidence(row: dict) -> dict:
    stage = row["stage"]
    confirmed = [
        f"{objective.get('kill') or objective.get('item') or objective.get('interact')}: "
        f"{objective['current']}/{objective['needed']} satisfied"
        for objective in row["satisfied_objectives"]
    ]
    if stage == "ready_to_turn_in":
        confirmed.insert(0, "Server marked the quest ready to turn in.")
        pending = "Quest reward receipt."
    elif stage == "requirements_met_check_turn_in":
        confirmed.insert(0, "All observed objective requirements are met.")
        pending = "Check turn-in with the recipient and confirm the reward."
    elif row["remaining_objectives"]:
        pending = "Remaining objective credit."
    else:
        pending = "Objective completion or turn-in eligibility."
    return {
        "kind": "quest",
        "subject": row["title"] or f"Quest #{row['quest']}",
        "confirmed": confirmed,
        "needs_verification": pending,
    }


def _craft_evidence(recipes, inventory, craft_receipts) -> list[dict]:
    carried = Counter()
    for item in inventory:
        carried[item["entry"]] += item["count"]
    confirmed_recipes = {event["recipe"] for event in craft_receipts if event.get("outputs")}
    evidence = []
    for recipe in recipes:
        confirmed = [
            f"Carrying {carried[item['item']]} × {item.get('name') or item['item']}."
            for item in recipe.get("outputs", ())
            if carried[item["item"]]
        ]
        if recipe["recipe"] in confirmed_recipes:
            confirmed.insert(0, "Craft and output receipt observed earlier.")
        if recipe.get("can_craft"):
            confirmed.append("Recipe ready with carried reagents.")
        missing = [
            f"{item['missing']} × {item.get('name') or item['item']}"
            for item in recipe.get("missing_reagents", ())
        ]
        evidence.append(
            {
                "kind": "craft",
                "subject": recipe["name"],
                "confirmed": confirmed,
                **(
                    {"outstanding": "Missing reagents for another craft: " + ", ".join(missing)}
                    if missing
                    else {}
                ),
                "needs_verification": (
                    None if recipe["recipe"] in confirmed_recipes else "Craft output receipt."
                ),
            }
        )
    return evidence


def _travel_evidence(destinations: list[str], recent: list[dict]) -> list[dict]:
    attempts = {}
    for row in recent:
        if row["action"] == "travel_to_known_place" and (target := row["args"].get("destination")):
            attempts[target.casefold()] = (target, row)
    names = dict.fromkeys([*(name for name, _ in attempts.values()), *destinations])
    known = {name.casefold() for name in destinations}
    progress = []
    for name in names:
        key = name.casefold()
        _, attempt = attempts.get(key, (None, {}))
        arrived = (
            attempt.get("result") == "arrived"
            and attempt.get("status") == "done"
            and attempt.get("revision") == BUILTIN_SKILL_REVISION
        )
        confirmed = ["Destination has an observed position."] if key in known else []
        if arrived:
            confirmed.append("Arrival verified on the last travel attempt.")
        progress.append(
            {
                "kind": "travel",
                "subject": name,
                "confirmed": confirmed,
                "needs_verification": None if arrived else "Arrival.",
            }
        )
    return progress


def _quest_road_directions(snapshot: dict) -> list[dict]:
    """Keep short excerpts of player-visible road instructions near the travel skills."""
    clues = []
    quests = snapshot.get("quests", {})
    for quest in snapshot["quest_log"]:
        observed = quests.get(quest, {})
        text = " ".join(observed.get(field) or "" for field in ("objective_text", "details"))
        sentences = re.split(r"\$[bB]|(?<=[.!?])\s+|\n", text)
        for sentence in sentences:
            if re.search(r"\b(?:road|path|trail|highway)\b", sentence, re.IGNORECASE) and re.search(
                r"\b(?:follow|take|travel|walk|head|go|along|turn|stay)\b",
                sentence,
                re.IGNORECASE,
            ):
                entry = {"quest": quest, "text": sentence.strip()[:320]}
                if entry not in clues:
                    clues.append(entry)
    return clues[:4]


def _visible_quest_markers(snapshot):
    marked = (
        unit
        for unit in snapshot["nearby"]
        if unit.get("name") and unit.get("alive") and unit.get("quest_marker") not in (None, "none")
    )
    return [
        {key: unit[key] for key in ("name", "distance", "quest_status", "quest_marker")}
        for unit in sorted(
            marked,
            key=lambda row: (
                row.get("quest_status") != "available"
                and row["quest_marker"] not in REWARD_MARKERS,
                row["distance"],
            ),
        )
    ]


def _visible_reward_npcs(snapshot: dict) -> list[str]:
    names = Counter(
        unit["name"].casefold()
        for unit in snapshot["nearby"]
        if unit.get("type") == "creature" and unit.get("alive") and unit.get("name")
    )
    return list(
        dict.fromkeys(
            unit["name"] if names[unit["name"].casefold()] == 1 else unit["guid"]
            for unit in snapshot["nearby"]
            if unit.get("type") == "creature"
            and unit.get("alive")
            and unit.get("name")
            and unit.get("quest_marker") in REWARD_MARKERS
            and ((flags := unit.get("npc_flags")) is None or flags & UNIT_NPC_FLAG_QUESTGIVER)
        )
    )


def _reward_choice_offer(snapshot: dict) -> dict:
    dialog = snapshot.get("dialog") or {}
    choices = dialog.get("choice_item_rewards") or []
    quest = dialog.get("quest_id")
    if (
        dialog.get("kind") != "offer_reward"
        or len(choices) < 2
        or quest not in snapshot["quest_log"]
    ):
        return {}
    unit = _dialog_source(snapshot, dialog)
    if (
        not unit
        or not unit.get("alive")
        or unit["distance"] > 6
        or unit.get("quest_marker") not in REWARD_MARKERS
    ):
        return {}
    return {
        "quest": quest,
        "recipient": _dialog_target(snapshot, unit),
        "guid": unit["guid"],
        "choices": [(row["item"], row.get("name")) for row in choices],
    }


def _dialog_target(snapshot: dict, source: dict) -> str:
    name = source.get("name")
    if (
        name
        and sum(
            unit.get("type") == "creature"
            and unit.get("alive")
            and (unit.get("name") or "").casefold() == name.casefold()
            for unit in snapshot["nearby"]
        )
        == 1
    ):
        return name
    return source["guid"]


def _dialog_source(snapshot: dict, dialog: dict) -> dict | None:
    guid = dialog.get("guid")
    if type(guid) is not int:
        return None
    return next(
        (row for row in snapshot["nearby"] if int(row["guid"], 16) == guid),
        None,
    )


def _open_dialog_options(snapshot: dict) -> tuple[dict, list[dict]]:
    dialog = active_gossip(snapshot)
    if dialog is None:
        return {}, []
    npc_key = f"0x{dialog['guid']:016x}"
    known = {
        (row.get("option_id"), row.get("option_text"))
        for row in learned_directions(snapshot)
        if (row.get("npc_guid") or "").casefold() == npc_key
    }
    return dialog, [row for row in gossip_options(dialog) if (row["id"], row["name"]) not in known]


def _dialog_quest_entries(snapshot: dict, dialog: dict) -> list[dict]:
    source = _dialog_source(snapshot, dialog)
    if not source or not source.get("alive") or source["distance"] > 6:
        return []
    quest_log = snapshot["quest_log"]
    target = _dialog_target(snapshot, source)
    kind = dialog.get("kind")
    offers = (
        dialog.get("quests", dialog.get("quest_items")) or []
        if kind in {"gossip", "quest_list"}
        else []
    )
    label = quest_labels(snapshot)
    entries = []
    for row in offers:
        quest = row.get("quest_id")
        if type(quest) is not int:
            continue
        # The server marks reward entries with quest icon 4, independently of quest log flags.
        if quest in quest_log and row.get("quest_icon") == 4:
            call = {"action": "turn_in", "target": target, "quest": quest}
            entries.append({"label": f"Turn in {label[quest]}", "call": call})
        elif quest not in quest_log and row.get("quest_icon") != 4:
            entries.append(
                {"label": f"Accept {label[quest]}", "call": {"action": "accept", "quest": quest}}
            )

    quest = dialog.get("quest_id")
    if type(quest) is int:
        if kind == "quest_details" and quest not in quest_log:
            entries.append(
                {"label": f"Accept {label[quest]}", "call": {"action": "accept", "quest": quest}}
            )
        elif quest in quest_log and (
            kind == "offer_reward"
            and source.get("quest_marker") in REWARD_MARKERS
            or kind == "request_items"
            and dialog.get("completable") == "completeable"
        ):
            entries.append(
                {
                    "label": f"Turn in {label[quest]}",
                    "call": {"action": "turn_in", "target": target, "quest": quest},
                }
            )
    return entries


def _dialog_entries(snapshot: dict, dialog: dict, *, gossip_enabled: bool) -> list[dict]:
    if offer := _reward_choice_offer(snapshot):
        entries = []
        for index, (item, name) in enumerate(offer["choices"]):
            choice = f"{index} ({name})" if name else index
            entries.append(
                {
                    "label": name or f"Reward item #{item}",
                    "call": {
                        "action": "turn_in",
                        "target": offer["recipient"],
                        "quest": offer["quest"],
                        "choice": choice,
                    },
                }
            )
        return entries
    entries = _dialog_quest_entries(snapshot, dialog)
    if gossip_enabled and dialog.get("kind") == "gossip":
        _, options = _open_dialog_options(snapshot)
        entries.extend(
            {
                "label": option["name"] or f"Option {option['id']}",
                "call": {"action": DIALOG_OPTION_SKILL, "option": option["id"]},
            }
            for option in options
        )
    return entries


def _observed_skill_inputs(
    snapshot: dict,
    sightings: Mapping,
    *,
    dialog_choices_enabled: bool = True,
) -> dict[str, tuple[str, list]]:
    """Enumerate player-visible inputs for UI actions and discovered travel."""
    nearby = snapshot["nearby"]
    map_id = snapshot["character"]["map_id"]
    pins = learned_directions(snapshot)
    npcs = list(
        dict.fromkeys(
            unit["name"]
            for unit in nearby
            if unit["type"] == "creature" and unit.get("alive") and unit.get("name")
        )
    )
    known = list(
        dict.fromkeys(
            [
                *npcs,
                *(
                    unit["name"]
                    for unit in nearby
                    if unit["type"] in {"gameobject", "player"} and unit.get("name")
                ),
                *(name for name, sighting in sightings.items() if sighting["map_id"] == map_id),
                *(
                    dot["name"]
                    for dot in snapshot.get("minimap_turn_ins", ())
                    if dot.get("name")
                    and dot_location(snapshot, dot["name"].casefold())
                    and sightings.get(dot["name"].casefold(), {}).get("map_id") != map_id
                ),
                *(pin["name"] for pin in pins if pin.get("name") and pin.get("map_id") == map_id),
            ]
        )
    )
    dialog = snapshot.get("dialog") or {}
    offered = dialog.get("quests", dialog.get("quest_items")) or []
    quest_ids = [row["quest_id"] for row in offered if isinstance(row.get("quest_id"), int)]
    if dialog.get("kind") == "quest_details" and isinstance(dialog.get("quest_id"), int):
        quest_ids.append(dialog["quest_id"])
    if dialog.get("guid") is not None and not any(
        int(unit["guid"], 16) == dialog["guid"] and unit["distance"] <= 6 for unit in nearby
    ):
        quest_ids = []
    gossip, options = _open_dialog_options(snapshot)
    source = _dialog_source(snapshot, gossip)
    dialog_entries = _dialog_entries(snapshot, dialog, gossip_enabled=dialog_choices_enabled)
    dialog_npc = _dialog_source(snapshot, dialog)
    if dialog_entries and dialog_npc:
        npcs = [name for name in npcs if name != dialog_npc.get("name")]
    if source and (
        (dialog_choices_enabled and options)
        or (
            not options
            and not offered
            and any(
                (pin.get("npc_guid") or "").casefold() == source["guid"].casefold() for pin in pins
            )
        )
    ):
        npcs = [name for name in npcs if name != source.get("name")]

    inventory = snapshot.get("inventory", ())
    equipped = {row["guid"] for row in snapshot.get("equipment", ()) if row}
    auras = (snapshot.get("character") or {}).get("auras", ())
    spell_references = list(
        dict.fromkeys(
            reference
            for spell in snapshot.get("spellbook", ())
            if not spell.get("passive")
            for reference in (spell["id"], *reference_names(spell))
        )
    )
    reward_targets = list(
        dict.fromkeys(
            [
                *_visible_reward_npcs(snapshot),
                *(
                    entry["call"]["target"]
                    for entry in dialog_entries
                    if entry["call"]["action"] == "turn_in"
                ),
            ]
        )
    )
    return {
        "read": ("quest", sorted({*snapshot.get("quests", {}), *snapshot["quest_log"]})),
        "follow_road_segment": (
            "heading",
            list(ROAD_FOLLOW_SKILL["input_schema"]["heading"]["enum"])
            if QuestSkills._road_headings(snapshot) and not snapshot.get("transport")
            else [],
        ),
        "equip": (
            "item",
            reference_options(
                (
                    row
                    for row in inventory
                    if (row.get("inventory_type") or row.get("category") == "Bag")
                    and row.get("guid") not in equipped
                ),
                key="entry",
            ),
        ),
        "repair": (
            "target",
            service_options(nearby, lambda unit: unit.get("can_repair") and unit.get("alive")),
        ),
        "cancel_aura": (
            "spell",
            reference_options((row for row in auras if row.get("cancelable")), key="spell"),
        ),
        "cast": ("spell", spell_references),
        "accept": ("quest", sorted(set(quest_ids) - snapshot["quest_log"].keys())),
        "talk": (
            "target",
            list(
                dict.fromkeys(
                    unit["name"]
                    for unit in nearby
                    if unit["type"] == "creature"
                    and unit.get("alive")
                    and unit.get("name")
                    and unit.get("npc_flags") != 0
                    and unit["name"] in npcs
                )
            ),
        ),
        DIALOG_OPTION_SKILL: (
            "option",
            [
                *reference_options(options, key="id"),
                *(
                    row["label"]
                    for row in dialog_entries
                    if row["call"]["action"] != DIALOG_OPTION_SKILL
                ),
            ],
        ),
        "approach_known_target": ("target", known),
        "travel_to_known_place": ("destination", _known_destinations(snapshot)),
        "turn_in": ("target", reward_targets if snapshot["quest_log"] else []),
        "loot": (
            "target",
            list(
                dict.fromkeys(
                    unit["name"] for unit in nearby if unit.get("name") and is_loot_target(unit)
                )
            ),
        ),
        "use": ("item", reference_options(inventory, key="entry")),
    }


def _observations_changed(
    before: dict, after: dict, action: str, *, include_navigation: bool = True
) -> bool:
    if any(
        before.get(key) != after.get(key)
        for key in ("quest_log", "inventory", "professions", "tracked_resources")
    ):
        return True
    old_character, character = before["character"], after["character"]
    if any(
        old_character.get(key) != character.get(key)
        for key in ("map_id", "in_combat", "alive", "xp", "level")
    ):
        return True
    aura_states = [
        {
            (aura["spell"], aura.get("slot"), aura.get("applications"))
            for aura in row.get("auras", ())
        }
        for row in (old_character, character)
    ]
    if aura_states[0] != aura_states[1]:
        return True
    if action in {"rest", "cast"} and (character.get("health") or 0) > (
        old_character.get("health") or 0
    ):
        return True
    if action == "rest" and (character.get("mana") or 0) > (old_character.get("mana") or 0):
        return True
    if include_navigation:
        positions = [
            tuple(round(position[axis]) for axis in ("x", "y", "z")) if position else None
            for position in (old_character.get("position"), character.get("position"))
        ]
        if positions[0] != positions[1] or before.get("dialog") != after.get("dialog"):
            return True
    # A retained target changing state is progress even if no inventory or quest
    # field has changed yet. Ignore movement and damage-only changes.
    old_units = {
        unit["guid"]: (unit.get("alive"), unit.get("lootable")) for unit in before.get("nearby", ())
    }
    return any(
        unit["guid"] in old_units
        and (unit.get("alive"), unit.get("lootable")) != old_units[unit["guid"]]
        for unit in after.get("nearby", ())
    )


def _write_json(path: Path, value: object) -> None:
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n")
    pending.replace(path)


@dataclass(frozen=True, slots=True)
class PlannerReaction:
    events: tuple[str, ...]
    match: dict[str, str | int | bool]
    skill: SkillRef
    inputs: dict


def _planner_reaction(value) -> PlannerReaction | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"events", "match", "skill", "inputs"}:
        raise ValueError("reaction requires events, match, skill, and inputs")
    events = value["events"]
    if (
        not isinstance(events, list)
        or not 1 <= len(events) <= 4
        or any(
            not isinstance(event, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", event)
            for event in events
        )
    ):
        raise ValueError("reaction events must be one to four journal event kinds")
    match = value["match"]
    if (
        not isinstance(match, dict)
        or len(match) > 6
        or any(
            not key or len(key) > 64 or type(field) not in (str, int, bool)
            for key, field in match.items()
        )
    ):
        raise ValueError("reaction match must contain up to six exact event fields")
    if not isinstance(value["inputs"], dict):
        raise ValueError("reaction skill inputs must be an object")
    return PlannerReaction(
        tuple(dict.fromkeys(events)), match, _skill_ref(value["skill"]), value["inputs"]
    )


@dataclass(frozen=True, slots=True)
class PlannerDecision:
    kind: Literal["skill", "finish", "describe_skill", "inspect_state", "remember_social"]
    skill: SkillRef | None = None
    inputs: dict = field(default_factory=dict)
    reason: str = ""
    reaction: PlannerReaction | None = None
    inspection: StateInspection | None = None
    inspection_batch: tuple[StateInspection, ...] = ()


def _inspection_decision(inputs: Mapping, reason: str) -> PlannerDecision:
    if set(inputs) == {"queries"}:
        raw = inputs["queries"]
        if not isinstance(raw, list) or not 1 <= len(raw) <= INSPECTION_BATCH:
            raise ValueError("inspect_state queries must be a batch of one to three objects")
    else:
        raw = [inputs]
    if any(
        not isinstance(row, Mapping)
        or set(row) - {"section", "match", "offset"}
        or "section" not in row
        for row in raw
    ):
        raise ValueError("inspect_state requires a section and accepts optional match and offset")
    queries = tuple(StateInspection(**_normalize_inputs(row)) for row in raw)
    return PlannerDecision(
        "inspect_state",
        reason=reason,
        inspection=queries[-1],
        inspection_batch=queries,
    )


def _social_memory_decision(inputs: Mapping, reason: str) -> PlannerDecision:
    evidence, kind, note = inputs.get("evidence"), inputs.get("kind"), inputs.get("note", "")
    if (
        set(inputs) - {"evidence", "kind", "note"}
        or not isinstance(evidence, str)
        or not 1 <= len(evidence) <= 80
        or kind not in ("note", "commitment")
        or not isinstance(note, str)
        or len(note) > 320
        or (kind == "note" and not note.strip())
    ):
        raise ValueError("remember_social requires an evidence key and a note or commitment")
    return PlannerDecision(
        "remember_social",
        inputs={"evidence": evidence, "kind": kind, "note": note},
        reason=reason,
    )


def _skill_ref(value, fallback_revision: str | None = None) -> SkillRef:
    if isinstance(value, Mapping):
        extra = set(value) - {"name", "revision"}
        if extra:
            raise ValueError(f"unexpected skill reference fields: {sorted(extra)}")
        name = value.get("name")
        revision = value.get("revision") or fallback_revision
    elif isinstance(value, str):
        name = value.strip()
        revision = fallback_revision
        if "@" in name and revision is None:
            name, revision = name.rsplit("@", 1)
    else:
        raise ValueError("skill must be a name or {name, revision} object")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("skill name must be nonempty")
    if revision is None:
        revision = "latest"
    if not isinstance(revision, str) or not revision.strip():
        raise ValueError("skill revision must be nonempty")
    return SkillRef(name.strip(), revision.strip())


def _normalize_inputs(value: Mapping) -> dict:
    inputs = dict(value)
    # Step IDs are runtime bindings, never planner inputs. Older prompts exposed
    # them, so strip any echoed value before schema validation.
    inputs.pop("_step", None)
    for key in ("target", "destination"):
        if isinstance(inputs.get(key), str):
            inputs[key] = inputs[key].strip()
    if "reward_index" in inputs:
        if "choice" in inputs:
            raise ValueError("provide only one reward index")
        inputs["choice"] = inputs.pop("reward_index")
    return inputs


def decision(content: str) -> PlannerDecision:
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("planner reply must be an object")
    if {"intention", "intention_mode"} & value.keys():
        raise ValueError("Skill evidence is measured by the runtime")
    reason = value.pop("reason", "")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    reaction = _planner_reaction(value.pop("reaction", None))

    if "skill" in value and "action" not in value:
        raw_skill = value.pop("skill")
        revision = value.pop("revision", None)
        inputs = value.pop("inputs", {})
        if not isinstance(inputs, Mapping):
            raise ValueError("inputs must be an object")
        if value:
            raise ValueError(f"unexpected skill fields: {sorted(value)}")
        ref = _skill_ref(raw_skill, revision)
        normalized_inputs = _normalize_inputs(inputs)
        if reaction is not None and ref.name not in INTERRUPTIBLE_ACTIONS:
            raise ValueError("only movement and wait can arm a reaction")
        if ref.name == "remember_social":
            return _social_memory_decision(normalized_inputs, reason)
        if ref.name == "inspect_state":
            return _inspection_decision(normalized_inputs, reason)
        if ref.name == "describe_skill":
            extra = set(normalized_inputs) - {"skill", "name", "revision"}
            if extra:
                raise ValueError(f"unexpected describe_skill inputs: {sorted(extra)}")
            target = normalized_inputs.get("skill", normalized_inputs.get("name"))
            if target is None:
                raise ValueError("describe_skill requires a target skill")
            return PlannerDecision(
                "describe_skill",
                _skill_ref(target, normalized_inputs.get("revision")),
                reason=reason,
            )
        return PlannerDecision("skill", ref, normalized_inputs, reason, reaction)

    action = value.pop("action", None)
    if not isinstance(action, str) or not action:
        raise ValueError("planner reply must choose a skill or control action")
    if reaction is not None and action not in INTERRUPTIBLE_ACTIONS:
        raise ValueError("only movement and wait can arm a reaction")
    if action == "finish":
        if value:
            raise ValueError(f"unexpected finish fields: {sorted(value)}")
        return PlannerDecision("finish", reason=reason)
    if action == "inspect_state":
        return _inspection_decision(value, reason)
    if action == "remember_social":
        return _social_memory_decision(value, reason)
    if action == "describe_skill":
        raw_skill = value.pop("skill", value.pop("name", None))
        if raw_skill is None:
            raise ValueError("describe_skill requires a skill name")
        revision = value.pop("revision", None)
        if value:
            raise ValueError(f"unexpected describe_skill fields: {sorted(value)}")
        return PlannerDecision("describe_skill", _skill_ref(raw_skill, revision), reason=reason)

    # Accept the older flat action form as a compatibility path for models that
    # still emit action + args/inputs. The current prompt uses skill + inputs.
    if "skill" in value:
        raise ValueError("use either skill or action, not both")
    if "args" in value and "inputs" in value:
        raise ValueError("use only one of args or inputs")
    wrapped = value.pop("args", value.pop("inputs", None))
    revision = value.pop("revision", None)
    if wrapped is not None:
        if value or not isinstance(wrapped, Mapping):
            raise ValueError("nested inputs must be the only skill input object")
        inputs = dict(wrapped)
    else:
        inputs = dict(value)
    return PlannerDecision(
        "skill",
        _skill_ref(action, revision),
        _normalize_inputs(inputs),
        reason,
        reaction,
    )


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
        character = snapshot.get("character")
        if character is None:
            return
        alive = bool(character.get("alive"))
        if self.data["last_alive"] is True and not alive:
            self.data["deaths"] += 1
            if location := self._danger_location(snapshot):
                now = time.time()
                recent = self.data.setdefault("recent_deaths", [])
                recent.append({"t": now, **location})
                self.data["recent_deaths"] = [
                    death for death in recent if now - death["t"] <= RECENT_DEATH_WINDOW
                ][-20:]
        self.data["last_alive"] = alive
        self._save()

    @staticmethod
    def _danger_location(snapshot: dict) -> dict | None:
        character = snapshot.get("character") or {}
        corpse = snapshot.get("corpse") or {}
        if not character.get("alive") and corpse.get("result") == "found":
            position, map_id = corpse, corpse.get("map")
        else:
            position, map_id = character.get("position") or {}, character.get("map_id")
        if map_id is not None and "x" in position and "y" in position:
            return {"map": map_id, "x": position["x"], "y": position["y"]}
        return None

    def recent_deaths(self) -> list[dict]:
        now = time.time()
        # Time spent as a ghost cannot establish that a lethal area is safe.
        if self.data.get("last_alive") is False and self.data.get("recent_deaths"):
            now = self.data["recent_deaths"][-1]["t"]
        return [
            death
            for death in self.data.get("recent_deaths", ())
            if 0 <= now - death["t"] <= RECENT_DEATH_WINDOW
        ]

    @property
    def rewards(self) -> dict[int, dict]:
        return {int(key): value for key, value in self.data["rewards"].items()}

    def record_rewards(self, rewards: dict[int, dict]) -> None:
        self.data["rewards"] = {str(key): value for key, value in rewards.items()}
        self._save()

    def restore_quest_history(self, journal: Path, history=None) -> dict[int, dict]:
        """Read previously observed offers and recover names for old reward receipts."""
        rewards = self.rewards
        missing = {quest for quest, reward in rewards.items() if not reward.get("title")}
        restored, offers, givers = {}, {}, {}
        # Upgrade existing bounded histories from this character's own journal once.
        bootstrap = history and history.training and not history.model.private.get("quest:reward")
        owner = json.dumps(history.owner).encode() if bootstrap else None
        info = {}
        level = session = None
        with suppress(OSError), journal.open("rb") as stream:
            for line in stream:
                if not (
                    owner and (b'"entered_world"' in line or (owner in line and b'"level"' in line))
                ) and not any(
                    kind in line
                    for kind in (
                        b'"quest_info"',
                        b'"quest_rewarded"',
                        b'"dialog"',
                        b'"quest_accepted"',
                    )
                ):
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(row, dict):
                    continue
                if bootstrap:
                    kind = row.get("kind")
                    if kind == "entered_world":
                        session = (
                            row.get("journal_id") if row.get("guid") == history.owner else None
                        )
                        level = None
                    if session and row.get("journal_id") == session:
                        if (
                            kind == "unit_changed"
                            and row.get("guid") == history.owner
                            and row.get("level")
                        ):
                            level = row["level"]
                        if kind == "quest_info":
                            info[row["quest_id"]] = row
                        if kind == "quest_rewarded" and row.get("experience_reward") is not None:
                            inputs = reward_inputs(info.get(row["quest_id"], {}), level)
                            if inputs:
                                sample = Example(
                                    "quest:reward", inputs, {"xp": row["experience_reward"]}
                                )
                                history.training.remember(sample)
                                history.model.learn(sample)
                if row.get("kind") == "quest_accepted":
                    if row.get("giver_name") and row.get("map_id") is not None:
                        givers[row["guid"]] = (row["giver_name"], row["map_id"])
                    continue
                if row.get("kind") == "dialog":
                    source = row.get("source") or {}
                    row = row.get("dialog") or {}
                    if row.get("kind") == "quest_details" and row.get("title"):
                        offers[row["quest_id"]] = row
                        if source.get("name") and source.get("map_id") is not None:
                            givers[row["guid"]] = (source["name"], source["map_id"])
                elif row.get("kind") not in {"quest_info", "quest_rewarded"}:
                    continue
                for observed in (row, *(row.get("quests") or ())):
                    quest, title = observed.get("quest_id"), observed.get("title")
                    if quest in missing and isinstance(title, str) and title.strip():
                        restored[quest] = {**rewards[quest], "title": title}
        if restored:
            self.record_rewards({**rewards, **restored})
        return {
            quest: {"quest": row["title"], "giver": giver[0], "map_id": giver[1]}
            for quest, row in offers.items()
            if quest not in rewards and (giver := givers.get(row.get("guid")))
        }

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

    def __init__(
        self, backend: ModelBackend, audit, *, capture_inputs: bool = False, observe_prompt=None
    ) -> None:
        self.backend = backend
        self.audit = audit
        self.capture_inputs = capture_inputs
        self.observe_prompt = observe_prompt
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
        if self.observe_prompt is not None:
            self.observe_prompt(messages)
        if self.capture_inputs:
            self.audit("planner_input", messages=messages, max_tokens=max_tokens)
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
        if self.observe_prompt is not None:
            self.observe_prompt(messages)
        if self.capture_inputs:
            self.audit("planner_input", messages=messages, max_tokens=max_tokens)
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


DEFAULT_QUEST_PLANNER_BUDGET = PlannerBudget(input_tokens=6000, output_tokens=512)


class QuestBaseline:
    """A local or model-selected sequence of durable, one-skill work steps."""

    def __init__(
        self,
        player: PlayerAPI,
        backend: ModelBackend | None,
        tokenizer: QwenChatTokens | None,
        state_dir: Path,
        goal: str,
        *,
        local_planner: LocalQuestPlanner | None = None,
        goal_hint: str | None = None,
        scenario_skills: tuple[str, ...] | None = None,
        scenario_counterpart: tuple[str, str] | None = None,
        observe_step: Callable[[dict], Awaitable[None]] | None = None,
        death_budget: int = 0,
        interrupt_after_accept: bool = False,
        required_rewards: int | None = None,
        telemetry: AgentTelemetry | None = None,
        profession_skills: bool = False,
        completion_check: Callable[[], str | None] | None = None,
        progress_check: Callable[[dict, dict], dict | None] | None = None,
        learning_backends: tuple[ModelBackend, ModelBackend] | None = None,
        dreaming: bool | None = None,
        dream_advice: bool = True,
        memory_journal: Path | None = None,
        map_search_backend: ModelBackend | None = None,
        player_view_search: bool = False,
        local_exploration: bool = False,
        hierarchical_search: bool = False,
        planner_reply_timeout: float = 60.0,
        inference_admission: InferenceAdmission | None = None,
        planner_budget: PlannerBudget = DEFAULT_QUEST_PLANNER_BUDGET,
        survival: bool = False,
        predictive_mode: str | None = None,
        foundation=(),
    ) -> None:
        self.local_planner = local_planner
        if local_planner is not None:
            if any(x is not None for x in (backend, learning_backends, map_search_backend)):
                raise ValueError("Local planning does not use inference backends")
            local_exploration = True
            dreaming = False
            if local_planner.adventure and scenario_skills is None:
                scenario_skills = (*VENDOR_SKILLS, DIALOG_OPTION_SKILL, "open_trainer", "train")
            if required_rewards is None and completion_check is None:
                required_rewards = 1
        if required_rewards is not None and required_rewards < 1:
            raise ValueError("required_rewards must be positive")
        if dreaming is None:
            dreaming = os.getenv("WOWSWARM_DREAMING") == "1"
        self.dreaming = dreaming
        if dreaming:
            learning_backends = None
            map_search_backend = None
        self.player = player
        self.goal = goal
        self.goal_hint = goal_hint
        self.observe_step = observe_step
        self.death_budget = death_budget
        self.required_rewards = required_rewards
        self.completion_check = completion_check
        self.progress_check = progress_check
        self.planner_reply_timeout = planner_reply_timeout
        self.requires_evidence = required_rewards is not None or completion_check is not None
        self.telemetry = telemetry or AgentTelemetry()
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.mob_labels = MobLabels(self.state_dir / "mob-label-sequence")
        self.dream_candidates = dream_proposals(self.state_dir) if dreaming and dream_advice else []
        self.audit_path = self.state_dir / "decisions.jsonl"
        self.episodes = LearningEpisodes(
            player, self.state_dir / "episodes", goal, recurring_only=survival
        )
        self.memory_path = self.state_dir / "sightings.json"
        self.sightings = (
            json.loads(self.memory_path.read_text()) if self.memory_path.exists() else {}
        )
        self._sighting_cursor = 0
        self.tracker = TrialTracker(self.state_dir)
        self.run_number = self.tracker.begin()
        self.store = WorkPlanStore(self.state_dir / "work.sqlite")
        snapshot = player.snapshot()
        character = snapshot["character"]
        if character is None:
            raise RuntimeError("the player is not logged in")
        self.tracker.observe(snapshot)
        self.character = character["guid"]
        self.blocker_ledger = (
            BlockerLedger(self.character, goal, self.state_dir / "local-blockers.json")
            if local_planner and local_planner.adventure
            else None
        )
        self.control_path = self.state_dir / "control.json"
        self.survival = self.encounters = None
        self.last_effects = None
        if predictive_mode and not survival:
            raise ValueError("Prediction requires standing control")
        self.plateau = None
        self.predictions = None
        if predictive_mode:
            experience = Transitions(
                self.state_dir / "transitions.sqlite",
                player,
                self.character,
                foundation=foundation,
                bounded=bool(local_planner and local_planner.adventure),
            )
            self.predictions = PredictivePolicy(experience, predictive_mode)
        if survival:
            previous = (
                json.loads(self.control_path.read_text()) if self.control_path.exists() else {}
            )
            if previous and previous.get("character") != self.character:
                raise ValueError("Encounter state belongs to another character")
            self.control_metrics = previous.get(
                "metrics", {"local_actions": 0, "planner_calls": 0, "superseded": 0}
            )
            self.encounters = EncounterRecorder(self.state_dir)
            self.survival = SurvivalPolicy(
                player, self.encounters, self._control, previous.get("policy")
            )
            self.survival.last = previous.get("last_decision", {})
            self.survival.predictions = self.predictions
            self.episodes.encounter_summary = self.encounters.episode_summary
        self.memory_journal = memory_journal
        self.memory = AgentMemory(
            self.state_dir / "memory.sqlite",
            self.character,
            self.episodes.directory,
            character_name=character.get("name"),
        )
        self.memory.import_sightings(self.sightings)
        self.advice = self.consultant = None
        social_model = os.getenv("WOWSWARM_SOCIAL_MODEL")
        consultant_model = os.getenv("WOWSWARM_CONSULT_MODEL", social_model)
        adventure = local_planner.adventure if local_planner else None
        if adventure:
            adventure.advice = adventure.consultant = None
            if (social_model or consultant_model) and inference_admission is None:
                from wowswarm.inference.admission import ProcessSocialAdmission

                inference_admission = ProcessSocialAdmission(
                    self.state_dir.parent / ".social-admission"
                )
        if adventure and social_model:
            from .local_social import ItemAdvice

            self.advice = ItemAdvice(
                player,
                self._audit,
                self.state_dir / "item-sources.json",
                social_model,
                ledger=self.blocker_ledger,
                memory=self.memory,
                admission=inference_admission,
            )
            local_planner.adventure.advice = self.advice
            local_planner.adventure.sources.update(
                {k: v["source"] for k, v in self.advice.verified.items()}
            )
            if os.getenv("WOWSWARM_SOCIAL_OVERLAY") == "1":
                self.telemetry.correspondence = self.advice
        self.results: dict[str, SkillResult] = {}
        self._active_step_id: str | None = None
        self.remembered_quest_offers = self.tracker.restore_quest_history(
            memory_journal or self.state_dir / "client.jsonl",
            self.predictions.history if self.predictions and local_planner else None,
        )
        self.rewards = self.tracker.rewards
        self.recent = self._recent_actions()
        self.described_skill: dict | None = None
        self.state_inspection: StateInspection | None = None
        self.inspection_answers: list[InspectionAnswer] = []
        self.stalled_skills: frozenset[str] = frozenset()
        self.rejected_targets = RejectedTargets(self.state_dir / "rejected-targets.json")
        local_exploration = local_exploration or hierarchical_search
        self.search_revision = LOCAL_SEARCH_REVISION if local_exploration else MAP_SEARCH_REVISION
        if hierarchical_search:
            self.search_revision = HIERARCHICAL_SEARCH_REVISION
        self.search_map = (
            SearchMap(
                player,
                self.state_dir / "search-map.json",
                None
                if local_exploration
                else SearchLearner(
                    map_search_backend,
                    self._audit,
                    player_view=player_view_search,
                    admission=inference_admission,
                    agent=self.character,
                    preview=self.telemetry.set_search_preview,
                ),
                journal_path=memory_journal,
                local_exploration=local_exploration,
                hierarchical_search=hierarchical_search,
                record=self._audit,
                background_learning=True,
                directions=self.advice.search_region if self.advice else None,
                movement_revision=BUILTIN_SKILL_REVISION,
            )
            if local_exploration or map_search_backend is not None
            else None
        )
        self.skill_specs = SKILL_SPECS
        if profession_skills:
            shared_skills = (
                "approach_known_target",
                "search_nearby",
                "travel_to_known_place",
                "move_by_bearing",
                "fight",
                "engage",
                "cast",
                "equip",
                "use",
                "retreat",
                "rest",
                "loot",
                "wait",
            )
            self.skill_specs = {
                **PROFESSION_SKILLS,
                **{name: SKILL_SPECS[name] for name in shared_skills},
            }
        self.professions = ProfessionSkills(self.sightings) if profession_skills else None
        standard_vendor_skills = scenario_skills is None and not profession_skills
        if scenario_skills is None:
            scenario_skills = (
                (*VENDOR_SKILLS, DIALOG_OPTION_SKILL) if standard_vendor_skills else ()
            )
        scenario_skills = tuple(dict.fromkeys(scenario_skills))
        self.scenario_skills = None
        if scenario_skills:
            self.scenario_skills = ScenarioSkills(
                self.sightings, player, scenario_skills, scenario_counterpart
            )
            self.skill_specs = {
                **self.skill_specs,
                **{name: SCENARIO_SKILLS[name] for name in scenario_skills},
            }
        if self.search_map is not None:
            spec = MAP_SEARCH_SPEC
            if local_exploration:
                spec = {
                    **spec,
                    "description": "Search one viewpoint using past scans. "
                    "Optional compass heading and prefer_road bias local routes.",
                    "input_schema": {
                        **spec["input_schema"],
                        "heading": {
                            "type": "string",
                            "enum": list(LOCAL_BEARINGS),
                        },
                        "prefer_road": {"type": "boolean"},
                        "target_kind": {"type": "string", "enum": list(SEARCH_KINDS)},
                        "from_origin": {"type": "boolean"},
                    },
                }
            self.skill_specs = {**self.skill_specs, "explore_for": spec}
        self.town_survey = None
        if local_exploration:
            self.search_map.exploration.sightings = self.sightings
            self.town_survey = TownSurvey(self.search_map.exploration, self.sightings)
            self.skill_specs["survey_services"] = SURVEY_SPEC
        dream_points = {
            row["waypoint_id"]: row["waypoint"]
            for row in self.dream_candidates
            if "waypoint_id" in row
        }
        if dreaming:
            self.skill_specs = {
                **self.skill_specs,
                "scout_waypoint": {
                    "description": "Try a short leg toward a suggested dream waypoint.",
                    "input_schema": {
                        "waypoint": {
                            "type": "string",
                            "required": True,
                            "minLength": 1,
                        }
                    },
                    "tags": ("movement", "explore"),
                },
            }
        self.skill_specs = {**self.skill_specs, **RECOVERY_SKILLS}
        movement = {}
        if self.survival:
            movement = {
                "walk_out_of_obstacle": (
                    recover_geometry,
                    "Try a walkable local exit from blocked terrain on foot.",
                ),
                "request_unstuck": (
                    unstuck,
                    "Request the realm's Unstuck relocation. Subject to server cooldown.",
                ),
                "leave_water": (
                    leave_water,
                    "Find a navigable route out of deep water and swim to shore.",
                ),
            }
            for name, (_, description) in movement.items():
                self.skill_specs[name] = dict(
                    description=description,
                    input_schema={},
                    tags=("movement",),
                    expected_effects=("player position changes",),
                )
        inspection_sources = {
            "skill_library": lambda _: (
                {"name": card.ref.name, "revision": card.ref.revision, "when": card.description}
                for card in self.library.list_skills(limit=None)
            ),
            "sightings": lambda _: (
                {"name": name, **sighting} for name, sighting in self.sightings.items()
            ),
            "recent_actions": lambda _: reversed(self.recent),
            "interactables": self._interactables,
            "combat": lambda state: [self._combat_context(state)],
            "quests": self._inspect_quests,
            "quest_log": lambda state: self._inspect_quests(state, active_only=True),
            "quest_markers": _visible_quest_markers,
            "progress_evidence": self._progress_evidence,
        }
        if self.professions:
            inspection_sources["vendors"] = self.professions.vendor_inspection
            inspection_sources["trainers"] = self.professions.trainer_inspection
        elif self.scenario_skills and "open_vendor" in scenario_skills:
            inspection_sources["vendors"] = self.scenario_skills.vendor_inspection
        if self.scenario_skills and "open_trainer" in scenario_skills:
            inspection_sources["trainers"] = self.scenario_skills.trainer_inspection
        self.inspection_sections = tuple(
            dict.fromkeys((*INSPECTABLE_SECTIONS, *inspection_sources, *MEMORY_SECTIONS))
        )
        self.response_schema = _planner_response_schema(
            {"finish"} if self.requires_evidence else set(),
            specs=self.skill_specs,
            inspection_sections=self.inspection_sections,
            quest_names={},
            control=bool(survival),
        )
        quest_skills = self.professions or QuestSkills(self.sightings)
        if self.survival:
            if not {"fight", "retreat"} <= self.skill_specs.keys():
                raise ValueError("Standing defense needs fight and retreat")
            quest_skills.predictions = self.predictions
            if self.search_map and self.search_map.exploration:
                self.search_map.exploration.predictions = self.predictions
            quest_skills.rank_retreat_points = self.survival.retreat_points
            quest_skills.preview_retreat_routes = getattr(player, "preview_retreat_routes", None)

        async def scout_waypoint(ctx):
            point = dream_points.get(ctx.inputs["waypoint"])
            if point is None:
                return SkillResult("needs_replan", "That suggested waypoint is no longer active.")
            character = ctx.snapshot().get("character") or {}
            if character.get("map_id") != point["map_id"] or not character.get("position"):
                return SkillResult("needs_replan", "Dream waypoint is on a different map.")
            ground = await ctx.action(
                "project_walkable",
                point["x"],
                point["y"],
                character["position"]["z"],
                search=(5, 5, 22),
            )
            if ground is None:
                return SkillResult("needs_replan", "No walkable ground near the dream waypoint.")
            receipt = await ctx.action("move_to", *ground, max_yards=70)
            if receipt.get("stopped") == "step_limit":
                return SkillResult("progress", "Reached a waypoint leg. Check fresh surroundings.")
            if receipt["result"] == "arrived":
                return SkillResult("done", "Reached the dream waypoint. Check for the target.")
            return SkillResult("needs_replan", receipt.get("reason") or receipt["result"])

        instructions = PROFESSION_INSTRUCTIONS if profession_skills else INSTRUCTIONS
        instructions += "\nSkill signatures: " + skill_signatures(self.skill_specs)
        instructions += (
            "\nFor a fight or engage action, choose a creature by its exact tag from "
            "mob_targets, such as M7. Use the tag for the intended creature, even when "
            "names match. Quest givers and NPC services belong in conversation. "
            "A stale tag requires choosing from fresh observations. "
            "skull means too high to see the level. claim=other means another player "
            "has the kill credit. You can still defend yourself."
            "\nFor loot copy the full target from loot_targets. An M tag follows the same "
            "creature to its corpse. C tags are containers with unknown contents. If the "
            "corpse is gone, move on. Omit item to take everything including coins."
            "\n"
            "\nConsider skill_shortlist for actions that fit the current state. "
            "For other skills, use inspect_state section skill_library, then describe_skill "
            "for the full card. Use a visible GUID for other actions when names match. "
            "Skip rejected_targets until the target evidence changes. When the needed target "
            "is unavailable, choose a skill that helps find it. Do not substitute an unrelated "
            "target to make the same action valid."
        )
        instructions += (
            "\n"
            + PROGRESS_EVIDENCE_INSTRUCTIONS
            + "\n"
            + ITEM_CONTEXT_INSTRUCTIONS
            + "\n"
            + REACTION_INSTRUCTIONS
        )
        if self.search_map is not None:
            instructions += "\n" + (
                LOCAL_SEARCH_INSTRUCTIONS if local_exploration else MAP_SEARCH_INSTRUCTIONS
            )
        if hierarchical_search:
            instructions += (
                "\nRepeat explore_for for remote objectives. It remembers candidate areas, "
                "uses the quest giver's directions and checks local viewpoints. A road_signs "
                "arrow is the road direction from the post, not a known destination."
            )
        if dreaming:
            instructions += (
                "\nWhen upcoming_sleep is present, find a safe place away from active threats. "
                "Then use wait until logout. Continue defensive actions if attacked."
            )
        if self.dream_candidates:
            instructions += (
                "\nDream proposals are hypotheses. Apply only relevant advice and verify progress. "
                "If using one, include its advice_id in your reason. "
                "Use scout_waypoint with the waypoint_id if you choose a suggested location."
            )
        instructions += (
            "\nMemory records describe past observations. Confirm changing facts in current state. "
            "Use inspect_state for world_memory, episode_memory, or social_memory. "
            "Use remember_social with kind note or commitment and the key of its quoted "
            "conversation or mail record. Quoted text is historical evidence."
        )
        instructions += (
            "\nWhen finish is unavailable, the run ends automatically once the required "
            "evidence is observed. Continue taking useful gameplay actions until then."
        )
        if self.scenario_skills:
            instructions += (
                "\nFor goals outside the quest log, finish once observations confirm the goal."
            )
        if standard_vendor_skills:
            instructions += (
                "\nUse open_vendor to see a merchant's stock and prices. Use inspect_state "
                "with vendors to recall checked stock. Buy one bundle by item name or ID, "
                "naming the visible vendor when using a remembered catalogue. Sell takes a "
                "visible vendor, a specific carried item and a count from one stack. "
                "Check quest, equipment and supply needs before choosing what to sell. "
                "Use confirmed_vendor_activity to verify transactions."
            )
        instructions += (
            "\nIf an observed fact is missing from the prompt, use "
            '{"action":"inspect_state","section":"inventory","match":"item name or ID",'
            '"reason":"why the fact matters"}. Match is optional and filters by name or ID. '
            "Read inspection_result in the next prompt. Use offset only if it returns next_offset. "
            "Zero matches is an answer. Use facts already shown, such as missing reagents. "
            'Batch related questions using "queries":[{"section":"interactables","match":"name"},'
            '{"section":"recent_actions","match":"name"}]. '
            "Use inspection_dialogue with inspection_result, then take a gameplay action. "
            "Use each query once. If at a visible container, search_nearby only approaches it. "
            "Use loot to attempt to collect its contents. "
            "Sections: " + ", ".join(self.inspection_sections) + "."
            " Quest text offsets count characters. Offset 0 starts from the beginning."
        )
        if "send_letter" in scenario_skills:
            instructions += (
                "\nA matching sent receipt in confirmed_mail completes the outgoing letter. "
                "Use the inbox to find the reply, and use the read receipt to identify "
                "the letter to delete."
            )
        if "buyout" in scenario_skills:
            instructions += (
                "\nA confirmed bid means the auction is still active. A confirmed buyout "
                "means the item was sent to your mailbox. Use visible_mailboxes with open_mail "
                "to see the actual attachment letter ID. A null mail_inbox means you have not "
                "opened a mailbox yet."
            )
        instructions += (
            "\nFor an open conversation, current_dialog.entries lists the available menu "
            "entries with the exact call for each. Copy the action and inputs from the "
            "entry that advances your goal. A Turn in entry requests server verification "
            "and hands over required items. The read skill only returns quest text. "
            "When the dialog is waiting_for_reward_selection, pick a reward from "
            "current_dialog.entries and copy its choice."
        )
        instructions += (
            "\nWhen resurrection_options is present, become alive before pursuing the goal. "
            "Compare available methods, their observed outcomes, durability cost and sickness."
        )
        if profession_skills:
            instructions += "\n" + GATHER_WATCH_EXAMPLE
        if self.survival:
            instructions += (
                "\nSet your standing preference. balanced weighs progress and survival, "
                "cautious gives harm more weight, avoid_combat favors retreat on ties. "
                "Predictions can change the response during inference."
                "\nExplain how the action serves the goal. last_skill_effects are immediate "
                "client observations only. Check progress toward the goal separately."
            )
        if self.predictions and self.predictions.mode == "active":
            instructions += (
                "\nCompare action_consequences. They are "
                "ranked possibilities, not commands. Estimates summarize similar experiences. "
                "effect:<name> estimates the chance of that immediate change. work measures "
                "verified gains. Time suffixes show outcomes within that many seconds of "
                "dispatch, including later actions. Missing estimates are unknown. "
                "A completed call alone is not "
                "progress. same_state_returns counts previous attempts with unchanged state."
            )
        if self.predictions:
            instructions += (
                "\nStance delegates local defense and risky pull checks. "
                "Route and resurrection choices use predicted outcomes. "
                "When offered, survey_services checks a new viewpoint including interiors. "
                "service_options lists visible NPCs for sell/repair. For last_seen_targets "
                "approach by name using approach_known_target and verify visibility. "
                "Recent estimates describe similar attempts, not guaranteed outcomes. "
                "recent_kills_with_no_counter_gain earned XP without advancing that quest. "
                "Similar names can be different creatures. Check exact names before repeating."
            )
        recovery = self.scenario_skills or ScenarioSkills(self.sightings, player, (), None)
        self.recovery = recovery
        recovery.predictions = self.predictions
        recovery.observe_reclaim = self.tracker.observe
        recovery.dialog_entries = _dialog_entries
        implementations = {
            action: self._bind(
                action,
                self.search_map.search
                if action == "explore_for"
                else getattr(
                    recovery
                    if action in scenario_skills or action in RECOVERY_SKILLS or action == "engage"
                    else quest_skills,
                    action,
                ),
            )
            for action in self.skill_specs
            if action not in {"scout_waypoint", "survey_services"} and action not in movement
        }
        for name, (function, _) in movement.items():
            implementations[name] = self._bind(name, function)
        if self.town_survey:
            implementations["survey_services"] = self._bind("survey_services", self.town_survey.run)
        if dreaming:
            implementations["scout_waypoint"] = self._bind("scout_waypoint", scout_waypoint)
        # Keep old pins and their measurements bound to the original controller.
        if local_planner is not None and self.predictions and self.predictions.mode == "active":
            abilities = AbilityPolicy(
                player,
                self.state_dir / "abilities.json",
                model=self.predictions.history.model,
                record=self._audit,
                on_choice=self.telemetry.set_combat_choices,
            )
            implementations["adaptive_fight"] = self._bind(
                "fight", partial(quest_skills.fight, abilities=abilities)
            )
        library = SkillLibrary(self.state_dir / "skills.sqlite", implementations)
        revisions = {
            "explore_for": self.search_revision,
            "fight": FIGHT_SKILL_REVISION,
            "approach_known_target": GOTO_SKILL_REVISION,
            "use": USE_SKILL_REVISION,
            "rest": REST_SKILL_REVISION,
            "loot": "57",
            "choose_dialog_option": "56",
            "search_nearby": "56",
            "move_by_bearing": "56",
            "engage": "56",
            "equip": "56",
            "recover_and_hearth": "56",
        }
        for action, spec in self.skill_specs.items():
            if action == "fight":
                library.save(
                    SkillRef("fight", BUILTIN_SKILL_REVISION),
                    "fight",
                    description=LEGACY_FIGHT_SPEC["description"],
                    input_schema=LEGACY_FIGHT_SPEC["input_schema"],
                    expected_effects=LEGACY_FIGHT_SPEC["expected_effects"],
                    tags=LEGACY_FIGHT_SPEC["tags"],
                )
            library.save(
                SkillRef(action, revisions.get(action, BUILTIN_SKILL_REVISION)),
                action,
                defaults=spec.get("defaults"),
                expected_effects=spec.get("expected_effects", ()),
                description=spec.get("description", ""),
                input_schema=spec.get("input_schema", {}),
                tags=spec.get("tags", ()),
            )
        if "adaptive_fight" in implementations:
            spec = self.skill_specs["fight"]
            library.save(
                SkillRef("fight", ADAPTIVE_FIGHT_REVISION),
                "adaptive_fight",
                description="Fight a visible enemy using abilities learned from local outcomes.",
                expected_effects=spec["expected_effects"],
                input_schema=spec["input_schema"],
                tags=spec["tags"],
            )
        self.library = library
        if self.survival:
            self.survival.library = library
        self.telemetry.track_skills(library)
        if inference_admission is not None and learning_backends is not None:
            reflector, author = learning_backends
            learning_backends = (
                BackgroundBackend(
                    reflector, inference_admission, self.character, "reflection", self._audit
                ),
                BackgroundBackend(
                    author, inference_admission, self.character, "authoring", self._audit
                ),
            )
        prediction_model = (
            self.predictions.history.model
            if self.predictions and self.predictions.mode == "active"
            else None
        )
        self.learning = (
            LearningLoop(
                self.episodes.directory,
                library,
                *learning_backends,
                memory=self.memory,
                prioritize_recent=inference_admission is not None,
                recurring_only=survival,
                prediction_model=prediction_model,
            )
            if learning_backends is not None
            else None
        )
        if self.predictions and self.learning:
            self.learning.propose_feature = self.predictions.history.propose
        if self.survival and self.learning:
            self.survival.trials = DefenseTrials(library, player, self._control, self.episodes)
        action_names = GAME_ACTIONS + PROFESSION_ACTIONS if profession_skills else GAME_ACTIONS
        if self.scenario_skills:
            extra_actions = VENDOR_ACTIONS if standard_vendor_skills else SCENARIO_ACTIONS
            action_names = tuple(dict.fromkeys((*action_names, *extra_actions)))
        if DIALOG_OPTION_SKILL in self.skill_specs:
            action_names = tuple(dict.fromkeys((*action_names, DIALOG_OPTION_SKILL)))
        actions = {name: getattr(player, name) for name in action_names}

        async def item_cooldowns(item):
            return player.item_cooldowns(item)

        self.release_for_recovery = Skill("release_spirit", recovery.release_as_ghost, timeout=10)
        actions.update(
            release_spirit=player.release_spirit,
            reclaim_corpse=player.reclaim_corpse,
            spirit_heal=player.spirit_heal,
            wait_for_hearthstone=player.wait_for_hearthstone,
            wait_for_item_cast=player.wait_for_item_cast,
            find_walkable_escape=player.find_walkable_escape,
            can_route_to=player.can_route_to,
            item_cooldowns=item_cooldowns,
            unstuck=player.unstuck,
        )
        if dry_escape := getattr(player, "find_dry_escape", None):
            actions["find_dry_escape"] = dry_escape
        if interrupt_after_accept:
            actions["accept_quest"] = self._interrupting_accept
        self.scheduler = ReactionScheduler(
            player,
            actions,
            library=library,
            prediction_model=prediction_model,
            skill_observations=self.survival.observations if self.survival else None,
            transitions=self.predictions.history if self.predictions else None,
        )
        self.telemetry.track_lifecycle(self.state_dir, self.scheduler)
        self.runner = WorkPlanRunner(
            self.store,
            self.scheduler,
            {"observe": self._check},
            on_result=self._record_authored_result,
        )
        self._decision_id = 0
        self._pending_reply: asyncio.Future[tuple[PlannerWakeup, ModelReply]] | None = None
        if self.local_planner is not None:
            if adventure and consultant_model:
                from .local_consultation import LocalConsultant

                self.consultant = adventure.consultant = LocalConsultant(
                    player,
                    adventure,
                    self.blocker_ledger,
                    self.skill_specs,
                    self._audit,
                    self.state_dir / "consultation.json",
                    inference_admission,
                    consultant_model,
                    getattr(self.telemetry, "dashboard_url", None),
                )
                self.telemetry.consultant = self.consultant
            self.wakeups = None
            return
        self.backend = AuditedBackend(
            backend,
            self._audit_model,
            capture_inputs=os.getenv("WOWSWARM_PHASE2_AUDIT") == "1",
            observe_prompt=self._bind_prompt_targets,
        )
        self.planner_admitted = asyncio.Event() if inference_admission is not None else None
        self.planner_context = PlannerContext(
            player,
            self.store,
            tokenizer,
            budget=planner_budget,
            instructions=instructions,
            observation_radius=RADIUS,
            supplement=self._supplement,
            supplement_row_sections=(
                "action_consequences",
                "progress_evidence",
                "quest_progress",
                "reward_confirmations",
                "remembered_quest_offers",
                "equipment_options",
                "consumables",
                VISIBLE_CREATURES,
                "visible_quest_markers",
                "minimap_turn_ins",
                "mob_targets",
                "loot_targets",
                "skill_shortlist",
                "quest_road_directions",
                "known_travel_destinations",
                "recent_actions",
                "rejected_targets",
                "same_name_targets",
            ),
            required_supplement_sections=(
                "resurrection_options",
                "standing_policy",
                "service_options",
                "stalled_attempts",
                "last_skill_effects",
                "same_state_returns",
                "action_consequences",
                "combat_situation",
                "current_dialog",
                "visible_quest_markers",
                "minimap_turn_ins",
                "interaction_feedback",
                "progress_evidence",
                "reward_confirmations",
                "quest_progress",
                "equipment_options",
            ),
            priority_supplement_sections=(
                "resurrection_options",
                "combat_situation",
                "current_dialog",
                "visible_quest_markers",
                "minimap_turn_ins",
                "home_travel",
                "loot_targets",
                "mob_targets",
                "consumables",
                "interaction_feedback",
                "equipment_options",
                "upcoming_sleep",
                "dream_proposals",
                "goal_hint",
                "progress_evidence",
                "reward_confirmations",
                "remembered_quest_offers",
                "map_search_learning",
                "storage_capacity",
                "quest_progress",
                "rejected_targets",
                "skill_shortlist",
                "quest_road_directions",
                "known_travel_destinations",
                "recent_actions",
                "same_name_targets",
            ),
            skills=library,
            skill_limit=min(100, (len(self.skill_specs)) + len(library.authored_cards())),
            inspection=lambda: self.state_inspection,
            inspection_history=lambda: tuple(self.inspection_answers),
            inspection_sources=inspection_sources,
            named_quests=True,
            memory=self.memory,
        )
        self.wakeups = PlannerWakeups(
            self.backend,
            self.planner_context,
            self._reply,
            coalesce_for=0,
            min_interval=0,
            retry_after=1.0,
            telemetry=self.telemetry,
            admission=inference_admission,
            agent=self.character,
            on_admitted=self._planner_admitted if inference_admission is not None else None,
            decision_trigger="step_ready",
        )

        if self.search_map is not None and self.search_map.learning is not None:
            self.search_map.learning.notify = self._waypoint_published

    def _control(self, kind=None, **data):
        if not self.survival:
            return
        if kind:
            self._audit(kind, **data)
        metric = {
            "local_tactic": "local_actions",
            "planner_request": "planner_calls",
            "decision_superseded": "superseded",
        }.get(kind)
        if metric:
            self.control_metrics[metric] += 1
        _write_json(
            self.control_path,
            {
                "character": self.character,
                "policy": self.survival.policy,
                "last_decision": self.survival.last,
                "encounters": self.encounters.summary(),
                **({"prediction": self.predictions.summary()} if self.predictions else {}),
                "last_skill_effects": self.last_effects,
                "metrics": self.control_metrics,
            },
        )

    def _waypoint_published(self, publication) -> None:
        reason = publication.error or "A learned waypoint is ready to check."
        self.wakeups.request(
            WakeupCause(
                "map_search_learning",
                reason,
                {"target": publication.target},
            )
        )

    def _planner_admitted(self, queue_seconds: float) -> None:
        self._audit_model("inference_admitted", role="planner", queue_seconds=queue_seconds)
        self.planner_admitted.set()

    def _audit(self, kind: str, **data) -> None:
        record = {"t": round(time.time(), 3), "kind": kind, **data}
        if kind in ("step", "local_plan", "tactic") and self.consultant:
            self.consultant.history.append(record)
        with self.audit_path.open("a") as log:
            log.write(json.dumps(record, default=str, allow_nan=False) + "\n")

        # A proposed skill can be rejected before execution and still form a planning loop.
        if kind == "invalid_action" and getattr(self, "episodes", None) is not None:
            try:
                rejected = decision(data["response"])
            except (KeyError, ValueError):
                return
            if rejected.kind == "skill" and rejected.skill is not None:
                snapshot = self.player.snapshot(radius=RADIUS)
                position = (snapshot.get("character") or {}).get("position")
                self.episodes.record_attempt(
                    {
                        "action": rejected.skill.name,
                        "args": rejected.inputs,
                        "status": "rejected",
                        "result": data.get("reason"),
                        "position": [round(position["x"]), round(position["y"])]
                        if position
                        else None,
                    },
                    snapshot,
                )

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
                        **({"no_path": True} if record.get("no_path") else {}),
                        **(
                            {"unfunded_repair": record["unfunded_repair"]}
                            if record.get("unfunded_repair")
                            else {}
                        ),
                        **({"status": record["status"]} if "status" in record else {}),
                        **({"reaction": record["reaction"]} if "reaction" in record else {}),
                    }
                )
        return recent[-18:]

    def _bind(self, action, function):
        def factory(inputs):
            async def execute(context):
                try:
                    with executing(action, getattr(context, "revision", "starter")):
                        result = await function(context)
                except TimeoutError:
                    result = SkillResult("needs_replan", "local skill timed out")
                if self._active_step_id is not None and context.cause is None:
                    self.results[self._active_step_id] = result
                return result

            can_start = None
            if action == "gather" and self.professions is not None:

                def can_start(_snapshot, event):
                    snapshot = self.player.snapshot(radius=RADIUS)
                    return (
                        self.professions.tracked_node(snapshot, inputs["target"], event) is not None
                    )

            stop = None
            before_dispatch = None
            if action in {"search_nearby", "explore_for", "survey_services"}:
                stop = SkillStop(
                    ("attack_started", "unit_changed"), _search_in_danger, SEARCH_COMBAT_STOP
                )
            if getattr(self, "survival", None):
                if action in INTERRUPTIBLE_ACTIONS | {"rest", "scout_waypoint"}:
                    stop = SkillStop(
                        ("attack_started", "unit_changed"),
                        _search_in_danger,
                        CONTACT_STOP,
                    )
                if action == "fight":
                    stop = SkillStop(
                        ("attack_started", "unit_changed", "melee", "spell_damage"),
                        self.survival.disengage,
                        "Risk changed during combat. Break contact.",
                    )
                if action in ("fight", "engage"):

                    def before_dispatch(snapshot):
                        return self.survival.check_target(snapshot, action, inputs)

            movable = action in INTERRUPTIBLE_ACTIONS

            def can_resume_movement(snapshot):
                character = snapshot.get("character") or {}
                return bool(
                    character.get("position")
                    and character.get("alive")
                    and character.get("in_combat") is False
                )

            return Skill(
                action,
                execute,
                precondition=can_start,
                stop=stop,
                before_dispatch=before_dispatch,
                interruptible=movable,
                restart_on_interrupt=movable,
                can_resume_after_reaction_failure=(
                    can_resume_movement
                    if action
                    in {
                        "approach_known_target",
                        "travel_to_known_place",
                        "move_by_bearing",
                        "search_nearby",
                        "follow_road_segment",
                    }
                    else None
                ),
            )

        return factory

    def _planner_skill_inputs(self, card, inputs: dict, quest_names: Mapping[int, str]) -> dict:
        ref = card.ref
        if ref.name == "fight" and set(inputs) - {"target"}:
            raise ValueError("fight only takes a target. Use cast for a specific spell.")
        # Main saved the same built-ins as revision 1 without input metadata.
        schema_ref = (
            SkillRef(
                ref.name,
                {
                    "explore_for": self.search_revision,
                    "approach_known_target": GOTO_SKILL_REVISION,
                    "use": USE_SKILL_REVISION,
                    "rest": REST_SKILL_REVISION,
                    "loot": "57",
                }.get(ref.name, BUILTIN_SKILL_REVISION),
            )
            if ref.revision == "1" and ref.name in self.skill_specs
            else ref
        )
        if schema_ref != ref:
            card = self.library.card(schema_ref)
        inputs = dict(inputs)
        if ref.name == "loot" and str(inputs.get("item")).strip().casefold() in {"all", "omit"}:
            inputs.pop("item")
        for key, value in inputs.items():
            expected = card.inputs.get(key, {}).get("type")
            if (
                isinstance(value, str)
                and (expected == "integer" or isinstance(expected, list) and "integer" in expected)
                and (number := numeric_reference(value)) is not None
            ):
                inputs[key] = number
        if "quest" in card.inputs and isinstance(inputs.get("quest"), str):
            quest_id = _resolve_quest_label(inputs["quest"], quest_names)
            inputs = {**inputs, "quest": quest_id}
        return self.library.validate_inputs(schema_ref, inputs)

    def _reaction(self, request: PlannerReaction, quest_names: Mapping[int, str]) -> Reaction:
        unknown = set(request.events) - OBSERVATION_KINDS
        if unknown:
            raise ValueError(
                f"Unknown reaction events {sorted(unknown)}. Use attack_started for combat."
            )
        card = self._skill_card(request.skill)
        ref = card.ref
        inputs = self._planner_skill_inputs(card, request.inputs, quest_names)
        skill, inputs = self.library.resolve(ref, inputs)
        attack = request.events == ("attack_started",)
        bind_attacker = inputs.get("target") == "$attacker"
        if bind_attacker and (not attack or ref.name != "fight"):
            raise ValueError("$attacker requires fight on attack_started")
        if attack and set(request.match) - {"target", "attacker"}:
            raise ValueError("attack_started has attacker and target GUID fields")

        def matches_event(event, current):
            me = (current.get("character") or {}).get("guid")
            if bind_attacker and (
                not me
                or event.data.get("target") != me
                or not event.data.get("attacker")
                or event.data["attacker"] == me
            ):
                return False
            for key, value in request.match.items():
                expected = me if value == "$self" else value
                actual = event.data.get(key)
                if expected is None or type(actual) is not type(expected) or actual != expected:
                    return False
            if ref.name != "turn_in":
                return True
            snapshot = self.player.snapshot(radius=RADIUS)
            target = inputs["target"].casefold()
            return inputs["quest"] in snapshot["quest_log"] and any(
                name.casefold() == target for name in _visible_reward_npcs(snapshot)
            )

        return Reaction(
            "planner_reaction",
            request.events,
            matches_event,
            replace(skill, timeout=skill.timeout or 45.0),
            inputs=inputs,
            bind_inputs=(lambda event: {"target": event.data["attacker"]})
            if bind_attacker
            else None,
        )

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

    def _record_authored_result(self, step: WorkStep, result: SkillResult) -> None:
        if step.skill.revision.startswith("authored-"):
            self.results[step.id] = result

    def _check(self, snapshot, step: WorkStep) -> StepCheck:
        if result := self.results.get(step.id):
            if result.status == "done":
                return StepCheck("satisfied", result.reason or "action completed")
            return StepCheck("ready", result.reason or "action failed")
        if step.skill.revision.startswith("authored-"):
            state = self.store.load()
            if state is not None and state.outcome_unknown:
                return StepCheck(
                    "abandon",
                    "authored skill was interrupted; choose from fresh state",
                )
        if step.skill.name == "accept" and step.inputs["quest"] in snapshot["quest_log"]:
            return StepCheck("satisfied", "fresh quest log confirms acceptance")
        if step.skill.name == "turn_in" and step.inputs["quest"] in self.rewards:
            return StepCheck("satisfied", "client received a quest reward")
        return StepCheck("ready", "ready for the selected action")

    def _observe_rewards(self, quests: Mapping[int, dict] | None = None) -> None:
        before = dict(self.rewards)
        for event in self.player.events(("quest_rewarded",)):
            quest = event["quest_id"]
            title = event.get("title") or self.rewards.get(quest, {}).get("title")
            self.rewards[quest] = {
                "quest": quest,
                "xp": event.get("experience_reward"),
                **({"title": title} if title else {}),
            }
        if quests:
            for quest, reward in self.rewards.items():
                if not reward.get("title") and (title := quests.get(quest, {}).get("title")):
                    self.rewards[quest] = {**reward, "title": title}
        if self.rewards != before:
            self.tracker.record_rewards(self.rewards)

    def _combat_context(self, snapshot):
        attackers = [
            {key: row[key] for key in ("name", "guid", "distance", "level") if key in row}
            for row in active_attackers(snapshot)[:4]
        ]
        failed = next(
            (
                row
                for row in reversed(self.recent)
                if row.get("action") == "fight" and row.get("status") == "needs_replan"
            ),
            None,
        )
        character = snapshot["character"]
        context = {
            "in_combat": character.get("in_combat", False),
            "self": {
                key: character[key]
                for key in ("level", "health", "max_health", "mana")
                if key in character
            },
            "active_attackers": attackers,
        }
        if failed and (target := failed["args"].get("target")):
            context["last_failed_fight"] = {
                "target": target,
                "spell": failed["args"].get("spell"),
                "result": failed["result"],
                "target_visible_now": bool(combat_target(snapshot, target)),
            }
        return context

    def _interactables(self, snapshot):
        return [
            {
                key: row[key]
                for key in ("name", "guid", "distance", "gameobject_type", "lootable")
                if key in row
            }
            | {"loot_candidate": is_loot_target(row)}
            for row in snapshot["nearby"]
            if row.get("type") == "gameobject" and row.get("name")
        ]

    def _interaction_feedback(self, snapshot):
        if not self.recent:
            return None
        last = self.recent[-1]
        target = last.get("args", {}).get("target")
        if not target or last["action"] not in {"approach_known_target", "search_nearby", "loot"}:
            return None
        unit = search_target(snapshot, target)
        if (
            not unit
            or unit.get("type") != "gameobject"
            or not is_loot_target(unit)
            or unit.get("distance", 100) > 6
        ):
            return None
        return {
            "nearby_object": {key: unit[key] for key in ("name", "guid", "distance")},
            "last_action": last["action"],
            "last_result": last["result"],
            **(
                {"approach_only": True}
                if last["action"] in {"approach_known_target", "search_nearby"}
                else {}
            ),
        }

    def _inspect_quests(self, snapshot, *, active_only=False):
        quests, log = snapshot.get("quests", {}), snapshot.get("quest_log", {})
        for quest in log if active_only else dict.fromkeys([*log, *quests]):
            observed = quests.get(quest, {})
            if quest not in log:
                yield {"quest": quest, **observed, "accepted": False}
                continue
            row = _quest_progress_row(snapshot, quest, observed)
            yield {
                "quest": quest,
                **_quest_evidence(row),
                **row,
                "server_log_complete": log[quest].get("complete", False),
            }

    def _progress_evidence(self, snapshot):
        quests = snapshot.get("quests", {})
        quest_rows = [
            _quest_progress_row(snapshot, quest, quests.get(quest, {}))
            for quest in snapshot.get("quest_log", {})
        ]
        quest_rows.sort(key=lambda row: row["stage"] == "objectives_pending")
        recipes = snapshot.get("recipes", ())
        rows = [
            *(_quest_evidence(row) for row in quest_rows),
            *(
                _craft_evidence(
                    recipes,
                    snapshot.get("inventory", ()),
                    self.player.events(("crafted",)),
                )
                if recipes
                else []
            ),
            *_travel_evidence(_known_destinations(snapshot), self.recent),
        ]
        task = f"{self.goal} {self.goal_hint or ''}".casefold()
        rows.sort(key=lambda row: row["subject"].casefold() not in task)
        return rows

    def _bind_prompt_targets(self, messages):
        loot = self.mob_labels.retain_prompt_tags(messages)
        # The schema was built before token trimming. Never offer an unseen loot
        # target, even when only containers remain after a corpse disappears.
        branches = self.response_schema["anyOf"]
        for branch in list(branches):
            props = branch["properties"]
            action = props["action"]["const"]
            if action == "loot":
                if loot:
                    props["target"]["enum"] = loot
                else:
                    branches.remove(branch)
            elif action in MOB_TAG_ACTIONS and "target" in props:
                # Bind to the exact visible tags left after prompt trimming.
                # Reaction placeholders are intentionally a separate schema.
                eligible = self.mob_labels.eligible_tags(self._deferred_pulls.get(action, ()))
                if eligible:
                    props["target"]["enum"] = eligible
                else:
                    branches.remove(branch)

    def _remember_position(self, unit: dict, map_id: int | None) -> bool:
        name = unit.get("name")
        position = unit.get("position")
        if (
            unit.get("type") not in {"creature", "gameobject"}
            or not name
            or map_id is None
            or not position
            or not all(axis in position for axis in ("x", "y", "z"))
        ):
            return False
        key = name.casefold()
        sighting = {
            "position": position,
            "map_id": map_id,
            "type": unit["type"],
            **({"npc_flags": unit["npc_flags"]} if "npc_flags" in unit else {}),
        }
        if self.sightings.get(key) == sighting:
            return False
        self.sightings[key] = sighting
        return True

    def _remember_sighting_events(self, events: list[dict]) -> None:
        # Use only visual contacts. A minimap tooltip or streamed template never
        # supplies a position.
        changed = False
        for event in events:
            if event["sequence"] <= self._sighting_cursor:
                continue
            self._sighting_cursor = event["sequence"]
            if event["kind"] in ("appeared", "identified"):
                changed |= self._remember_position(event, event.get("map_id"))
        if changed:
            _write_json(self.memory_path, self.sightings)

    def _observed_selectors(self, snapshot):
        # A reply can arrive before the memory worker's next batch.
        if (sequence := snapshot.get("event_sequence")) and sequence > self._sighting_cursor:
            self._remember_sighting_events(
                self.player.events(("appeared", "identified"), after=self._sighting_cursor)
            )
            self._sighting_cursor = max(sequence, self._sighting_cursor)
        inputs = _observed_skill_inputs(
            snapshot, self.sightings, dialog_choices_enabled=DIALOG_OPTION_SKILL in self.skill_specs
        )
        if self.professions:
            inputs.update(self.professions.observed_inputs(snapshot))
        if self.scenario_skills:
            inputs.update(self.scenario_skills.observed_inputs(snapshot))
        return inputs

    def _reject_target(self, action, field, value, snapshot, match, feedback):
        repeated = self.rejected_targets.remember(
            action, field, value, snapshot["character"]["map_id"], match, feedback
        )
        self._audit(
            "target_rejected", action=action, selector=value, repeated=repeated, reason=feedback
        )
        return repeated

    def _skill_choices(self, snapshot):
        inputs = self._observed_selectors(snapshot)
        rejected = self.rejected_targets.active(snapshot, inputs)
        available = {
            option["properties"]["action"]["const"] for option in self.response_schema["anyOf"]
        }
        broken = any(row and row.get("broken") for row in snapshot.get("equipment", ()))
        unfunded = repair_shortfall(snapshot)
        ready = [
            action
            for action, check in (
                ("leave_water", snapshot.get("breath") or snapshot.get("environmental_damage")),
                (
                    "walk_out_of_obstacle",
                    snapshot["character"].get("position")
                    and blocked_routes(snapshot["character"]["position"], self.recent),
                ),
                ("fight", active_attackers(snapshot)),
                ("retreat", snapshot["character"].get("in_combat")),
                ("equip", (snapshot.get("storage_capacity") or {}).get("bags_to_equip")),
                (
                    "sell",
                    (unfunded and sale_stacks(snapshot))
                    or (snapshot.get("storage_capacity") or {}).get("free_slots") == 0,
                ),
                ("repair", broken and not unfunded),
                (DIALOG_OPTION_SKILL, inputs.get(DIALOG_OPTION_SKILL, ("option", ()))[1]),
                ("loot", inputs["loot"][1]),
                ("survey_services", "survey_services" in available),
                ("turn_in", inputs["turn_in"][1]),
                ("follow_road_segment", inputs["follow_road_segment"][1]),
                ("travel_to_known_place", inputs["travel_to_known_place"][1]),
                ("search_nearby", any(row.action == "approach_known_target" for row in rejected)),
                (
                    "move_by_bearing",
                    any(
                        row.action in {"approach_known_target", "travel_to_known_place"}
                        for row in rejected
                    ),
                ),
                ("talk", inputs["talk"][1]),
            )
            if check
        ]
        descriptions = {
            "read": "Fetch missing quest text. It cannot perform or turn in an objective.",
            "approach_known_target": "Approach a known target, named minimap dot or pin.",
            "follow_road_segment": "Follow a nearby road along the bearing named in directions.",
            "search_nearby": "Look for an unseen named target along a clue or bearing.",
            "move_by_bearing": "Move once along a bearing, including beyond a road.",
            "travel_to_known_place": "Go to a destination already learned by name.",
        }
        authored = {card.ref.name: card.description for card in self.library.authored_cards()}
        names = dict.fromkeys(
            [
                *ready,
                "approach_known_target",
                "search_nearby",
                "move_by_bearing",
                "fight",
                "rest",
                *self.skill_specs,
                *authored,
            ]
        )
        shortlist = [
            {
                "skill": name,
                "when": authored.get(name)
                or descriptions.get(name)
                or self.skill_specs[name]["description"],
            }
            for name in names
            if name in available
            and (name in self.skill_specs or authored.get(name))
            and not (unfunded and name == "repair")
        ][:7]
        counts = Counter(unit["name"].casefold() for unit in snapshot["nearby"] if unit.get("name"))
        return {
            "skill_shortlist": shortlist,
            "rejected_targets": [
                {"skill": row.action, row.field: row.selector, "why": row.feedback}
                for row in reversed(rejected[-4:])
            ],
            "same_name_targets": [
                {
                    "name": unit["name"],
                    "guid": unit["guid"],
                    "yards": unit["distance"],
                    "alive": unit.get("alive"),
                    "lootable": unit.get("lootable"),
                }
                for unit in snapshot["nearby"]
                if unit.get("name") and counts[unit["name"].casefold()] > 1
            ][:12],
        }

    def _stalled_attempts(self, snapshot):
        char = snapshot["character"]
        if not (
            self.predictions
            and self.predictions.mode == "active"
            and char["alive"]
            and not char.get("in_combat")
            and char.get("position")
        ):
            return None
        evidence = self.predictions.history.plateau()
        if not evidence:
            return None
        evidence["review"] = "No verified gain over these attempts."
        # Recall locations only from this character's own visual history.
        words = json.dumps([r.get("args") for r in self.recent[-6:]]).casefold()
        broken = any(row and row.get("broken") for row in snapshot.get("equipment", ()))

        broken = broken and not repair_shortfall(snapshot)

        remembered = []
        for name, sighting in self.sightings.items():
            if sighting["map_id"] != char["map_id"] or not sighting.get("position"):
                continue
            repair = bool((sighting.get("npc_flags") or 0) & UNIT_NPC_FLAG_REPAIR)
            if name not in words and not (broken and repair):
                continue
            dx, dy = (sighting["position"][axis] - char["position"][axis] for axis in ("x", "y"))
            distance = round(math.hypot(dx, dy))
            if distance > 4:
                remembered.append(
                    dict(
                        name=name,
                        yards=distance,
                        bearing=compass_bearing(dx, dy),
                        **({"can_repair": True} if repair else {}),
                    )
                )
        if remembered:
            evidence["last_seen_targets"] = sorted(
                remembered,
                key=lambda r: (not (broken and r.get("can_repair")), r["yards"]),
            )[:3]
        return evidence

    def _resurrection_options(self, snapshot):
        character = snapshot["character"]
        healers = self.recovery.spirit_healers(snapshot)
        graveyard = self.recovery.release_graveyard(snapshot)
        travel = snapshot.get("home_travel") or {}
        locations = [h["position"] for h in healers] or ([graveyard] if graveyard else [])
        lethal = bool(locations) and all(
            sum(
                d["map"] == character["map_id"]
                and math.hypot(d["x"] - p["x"], d["y"] - p["y"]) < 20
                for d in self.tracker.recent_deaths()
            )
            >= 2
            for p in locations
        )
        return {
            "recover_and_hearth": {
                "available": bool(travel.get("destination") and travel.get("cooldown_ms") == 0),
                "effect": "Reclaim then immediately attempt to teleport home.",
            },
            "corpse": snapshot.get("corpse"),
            "repeated_deaths_near_corpse": self._repeated_deaths_near_corpse(snapshot),
            "recover_corpse": "Reclaim on reachable ground within range of the corpse.",
            "spirit_heal": {
                "available": bool(healers or graveyard),
                "repeated_deaths_at_healer": lethal,
                "visible_healers": [
                    {"name": unit.get("name"), "distance_yards": unit["distance"]}
                    for unit in healers
                ][:4],
                "observed_release_graveyard": graveyard,
                "additional_durability_loss_percent": 25,
                "affects": "equipped gear and gear in bags with durability",
                "durability_loss_basis": "percentage of each item's maximum durability",
                "resurrection_sickness": (
                    "Weakens combat while active. Normally none through level 10, "
                    "then 1 minute per level above 10 up to 10 minutes."
                ),
            },
            "level": character["level"],
        }

    def _repeated_deaths_near_corpse(self, snapshot):
        corpse = snapshot.get("corpse") or {}
        if corpse.get("result") != "found":
            return False
        return (
            sum(
                death["map"] == corpse["map"]
                and math.hypot(death["x"] - corpse["x"], death["y"] - corpse["y"]) <= 50
                for death in self.tracker.recent_deaths()
            )
            >= 2
        )

    def _supplement(self, snapshot):
        mob_targets = self.mob_labels.offer(snapshot)
        tagged = {"mob_targets": mob_targets} if mob_targets else {}
        if loot_targets := self.mob_labels.offer_loot(snapshot):
            tagged["loot_targets"] = loot_targets
        if getattr(self, "survival", None):
            tagged["standing_policy"] = {"stance": self.survival.policy, "last": self.survival.last}
            if snapshot.get("breath"):
                tagged["breath"] = snapshot["breath"]
            if snapshot.get("environmental_damage"):
                tagged["environmental_damage"] = snapshot["environmental_damage"]
            position = snapshot["character"].get("position")
            if position and (blocked := blocked_routes(position, self.recent)):
                tagged["blocked_routes"] = [
                    dict(action=r["action"], args=r["args"]) for r in blocked[:3]
                ]
            if deferred := getattr(self, "_deferred_pulls", None):
                tagged["standing_policy"]["deferred_pulls"] = {
                    action: [self.mob_labels.tag_for(guid) or guid for guid in sorted(guids)[:12]]
                    for action, guids in deferred.items()
                }
        if getattr(self, "last_effects", None):
            tagged["last_skill_effects"] = self.last_effects
        if getattr(self, "plateau", None):
            tagged["stalled_attempts"] = self.plateau
        skill_choices = self._skill_choices(snapshot)
        if getattr(self, "predictions", None) and self.predictions.mode == "active":
            services = service_context(snapshot, self.sightings)
            if getattr(self, "town_survey", None):
                self.town_survey.context(snapshot, services)
            space = (snapshot.get("storage_capacity") or {}).get("free_slots")
            if space and any(
                r["action"] == "sell" and r.get("result") == "sold" for r in self.recent[-12:]
            ):
                services["confirmed"] = (
                    f"Sale completed. {space} inventory slots are now free. "
                    "If making room was the purpose, resume the blocked task."
                )
            if services:
                tagged["service_options"] = services
            if self.survival and not snapshot["character"].get("ghost"):
                available = {
                    b["properties"]["action"]["const"] for b in self.response_schema["anyOf"]
                }
                tags = [
                    u
                    for u in mob_targets
                    if u["tag"]
                    in self.mob_labels.eligible_tags(
                        getattr(self, "_deferred_pulls", {}).get("fight", ())
                    )
                ]
                identities = {u["tag"]: self.mob_labels.resolve(u["tag"], snapshot) for u in tags}
                identities.update(
                    {
                        u["target"]: self.mob_labels.resolve_loot(u["target"], snapshot)
                        for u in loot_targets
                    }
                )
                choices, loops = rank_actions(
                    self.predictions,
                    snapshot,
                    available,
                    tags,
                    loot_targets,
                    services,
                    _visible_quest_markers(snapshot),
                    identities,
                )
                if choices:
                    tagged["action_consequences"] = choices
                if loops:
                    tagged["same_state_returns"] = loops
        recovery = (
            {"resurrection_options": self._resurrection_options(snapshot)}
            if snapshot["character"].get("ghost")
            else {}
        )
        search_map = getattr(self, "search_map", None)
        search = search_map.available(snapshot) if search_map is not None else []
        search_recovery = search_map.stalled_targets(snapshot, self.recent) if search_map else []
        search_learning = search_map.learning_status(snapshot) if search_map else None
        seen, gameobjects, names = [], [], set()
        quest_markers = _visible_quest_markers(snapshot)[:8]
        marker_context = {"visible_quest_markers": quest_markers} if quest_markers else {}
        if signs := road_signs(snapshot):
            marker_context["road_signs"] = [
                {k: v for k, v in sign.items() if k != "position"} for sign in signs[:8]
            ]
        if dots := snapshot.get("minimap_turn_ins"):
            marker_context["minimap_turn_ins"] = dots[:6]
        map_id = snapshot["character"]["map_id"]
        task_text = f"{self.goal} {self.goal_hint or ''}".casefold()
        spellbook = sorted(
            snapshot["spellbook"],
            key=lambda spell: (
                not (spell.get("name") and spell["name"].casefold() in task_text),
                spell.get("passive") is True,
                not spell.get("ready"),
                not spell.get("direct_damage"),
            ),
        )
        attackers = [
            {
                "name": unit.get("name"),
                "guid": unit["guid"],
                "distance": unit["distance"],
                **({"level": unit["level"]} if unit.get("level") else {}),
            }
            for unit in active_attackers(snapshot)[:6]
        ]
        confirmed_item_uses = [
            {key: row[key] for key in ("item_name", "entry", "spell", "result") if key in row}
            for row in self.player.events(("item_use_result",))[-8:]
        ]
        for unit in snapshot["nearby"]:
            name = unit.get("name")
            if (
                unit["type"] not in {"creature", "gameobject"}
                or not name
                or (unit["type"], name.casefold()) in names
            ):
                continue
            names.add((unit["type"], name.casefold()))
            self._remember_position(unit, map_id)
            if unit["type"] == "gameobject":
                gameobjects.append([name, unit["distance"], unit.get("gameobject_type")])
                continue
            label = "dead" if not unit["alive"] else "alive"
            seen.append(
                [
                    name,
                    unit["distance"],
                    label,
                    unit.get("lootable", False),
                    "skull" if unit.get("skull") else unit.get("level") or None,
                ]
            )
        _write_json(self.memory_path, self.sightings)
        visible_creatures = {VISIBLE_CREATURES: seen[:20]}
        learning = getattr(self, "learning", None)
        reflection = (
            {"historical_reflection": learning.latest_reflection}
            if learning is not None
            and learning.latest_reflection
            and not getattr(self, "memory", None)
            else {}
        )
        if getattr(self, "dreaming", False):
            notice = upcoming_sleep(self.state_dir)
            if notice:
                reflection["upcoming_sleep"] = notice
            if self.dream_candidates:
                reflection["dream_proposals"] = self.dream_candidates
        progress = self._progress_evidence(snapshot)[:8]
        progress_fields = {"progress_evidence": progress} if progress else {}
        item_context = {
            key: snapshot[key][:8]
            for key in ("equipment_options", "consumables")
            if snapshot.get(key)
        }

        home_travel = (
            {"home_travel": snapshot["home_travel"]} if snapshot.get("home_travel") else {}
        )

        if self.professions:
            return {
                **tagged,
                **skill_choices,
                **recovery,
                **reflection,
                **progress_fields,
                **home_travel,
                **item_context,
                **({"active_attackers": attackers} if attackers else {}),
                **self.professions.observations(snapshot),
                **marker_context,
                **({"goal_hint": self.goal_hint} if self.goal_hint else {}),
                **({"confirmed_item_uses": confirmed_item_uses} if confirmed_item_uses else {}),
                **({"described_skill": self.described_skill} if self.described_skill else {}),
                **visible_creatures,
                "visible_gameobjects": gameobjects[:12],
                "known_travel_destinations": _known_destinations(snapshot)[:12],
                "spellbook": spellbook[:8],
                "recent_actions": self.recent[-5:],
                "recently_stalled_skills": sorted(self.stalled_skills),
            }

        dialog = observed_dialog(snapshot) or {}
        if dialog.get("kind") == "gossip":
            dialog = active_gossip(snapshot) or {}
        display_dialog = {
            key: dialog[key]
            for key in (
                "kind",
                "guid",
                "quest_id",
                "title",
                "text",
                "objectives",
                "accepted",
                "source_status",
                "completable",
                "choice_item_rewards",
                "item_rewards",
                "money_reward",
                "reward_spell",
            )
            if key in dialog and dialog[key] not in (None, "", [])
        }
        if dialog.get("kind") == "quest_details" and isinstance(display_dialog.get("text"), str):
            dialog_excerpt = quest_text_excerpt(
                {
                    **dialog,
                    **snapshot["quests"].get(dialog.get("quest_id"), {}),
                }
            )
            display_dialog["text"] = dialog_excerpt.get("quest_details", "")
            if "quest_text_next_offset" in dialog_excerpt:
                display_dialog["quest_text_next_offset"] = dialog_excerpt["quest_text_next_offset"]
        entries = _dialog_entries(
            snapshot,
            dialog,
            gossip_enabled=DIALOG_OPTION_SKILL in self.skill_specs,
        )
        if entries:
            display_dialog["entries"] = entries[:16]
        if _reward_choice_offer(snapshot):
            display_dialog["status"] = WAITING_FOR_REWARD
        if display_dialog.get("kind") == "gossip":
            display_dialog["kind"] = "dialog_options"
        source = _dialog_source(snapshot, dialog)
        if source:
            display_dialog["source_distance_yards"] = source["distance"]
            if source.get("name"):
                display_dialog["source_name"] = source["name"]
            if source.get("quest_marker") is not None:
                display_dialog["source_quest_marker"] = source["quest_marker"]
        quest_log = snapshot["quest_log"]
        offers = dialog.get("quests", dialog.get("quest_items")) or []
        offers_by_id = {
            row["quest_id"]: row for row in offers if isinstance(row.get("quest_id"), int)
        }
        offered_ids = list(offers_by_id)
        if isinstance(dialog.get("quest_id"), int):
            offered_ids.insert(0, dialog["quest_id"])
        quest_ids = dict.fromkeys([*quest_log, *offered_ids])
        current_quests = []
        quest_progress = []
        misses = (
            self.predictions.history.uncredited_kills(snapshot)
            if getattr(self, "predictions", None) and self.predictions.mode == "active"
            else {}
        )
        for quest in quest_ids:
            observed = {**offers_by_id.get(quest, {}), **snapshot["quests"].get(quest, {})}
            quest_level = observed_quest_level(observed)
            level = {"quest_level": quest_level} if quest_level is not None else {}
            excerpt = quest_text_excerpt(observed)
            if quest in quest_log:
                row = _quest_progress_row(snapshot, quest, observed)
                if misses.get(quest) and any("kill" in o for o in row["remaining_objectives"]):
                    row["recent_kills_with_no_counter_gain"] = misses[quest]
                quest_progress.append(row)
            state = quest_log.get(quest)
            if state is not None and "complete" in state:
                state = dict(state)
                state["server_log_complete"] = state.pop("complete")
            current_quests.append(
                {
                    "quest": quest,
                    "title": observed.get("title"),
                    **level,
                    "accepted": quest in quest_log,
                    "state": state,
                    "objective": excerpt["objective"],
                    "details": excerpt.get("quest_details", ""),
                    **(
                        {"quest_text_next_offset": excerpt["quest_text_next_offset"]}
                        if "quest_text_next_offset" in excerpt
                        else {}
                    ),
                    "requirements": observed.get("objectives"),
                }
            )
        observed_quests = snapshot["quests"]
        self._observe_rewards(observed_quests)
        recent_rewards = list(self.rewards.values())[-6:]
        reward_quests = dict(observed_quests)
        for reward in recent_rewards:
            quest = reward["quest"]
            observed = observed_quests.get(quest, {})
            if not observed.get("title") and (title := reward.get("title")):
                reward_quests[quest] = {**observed, "title": title}
            else:
                reward_quests.setdefault(quest, observed)
        reward_labels = quest_labels({**snapshot, "quests": reward_quests})
        reward_confirmations = [
            {
                **reward,
                "quest": reward_labels[reward["quest"]],
                "title": reward_quests[reward["quest"]].get("title"),
                "status": "already_claimed",
            }
            for reward in recent_rewards
        ]
        remembered_offers = [
            {"quest": row["quest"], "giver": row["giver"], "status": "previously_offered"}
            for quest, row in getattr(self, "remembered_quest_offers", {}).items()
            if not quest_log
            and quest not in self.rewards
            and row["map_id"] == map_id
            and self.sightings.get(row["giver"].casefold(), {}).get("map_id") == map_id
        ][-6:]
        recent_turn_ins = [row for row in self.recent[-12:] if row["action"] == "turn_in"][-3:]
        recent_deaths = self.tracker.recent_deaths()[-6:]
        road_headings = QuestSkills._road_headings(snapshot)
        road_directions = _quest_road_directions(snapshot)
        reward_npcs = _visible_reward_npcs(snapshot)
        combat = self._combat_context(snapshot)
        interaction = self._interaction_feedback(snapshot)
        in_danger = combat["in_combat"] or combat["active_attackers"]
        return {
            **tagged,
            **skill_choices,
            **recovery,
            **({"combat_situation": combat} if in_danger else {}),
            **progress_fields,
            **home_travel,
            **item_context,
            **({"interaction_feedback": interaction} if interaction else {}),
            **(
                {"storage_capacity": snapshot["storage_capacity"]}
                if snapshot.get("storage_capacity")
                else {}
            ),
            **({"quest_progress": quest_progress[:10]} if quest_progress else {}),
            **({"search_available": search} if search else {}),
            **({"map_search_recovery": search_recovery} if search_recovery else {}),
            **({"map_search_learning": search_learning} if search_learning else {}),
            **reflection,
            **({"reward_confirmations": reward_confirmations} if reward_confirmations else {}),
            **({"remembered_quest_offers": remembered_offers} if remembered_offers else {}),
            **({"recent_deaths": recent_deaths} if recent_deaths else {}),
            **marker_context,
            **({"visible_reward_npcs": reward_npcs} if reward_npcs else {}),
            **({"recent_turn_ins": recent_turn_ins} if recent_turn_ins else {}),
            **({"active_attackers": attackers} if attackers else {}),
            **({"quest_road_directions": road_directions} if road_directions else {}),
            **(
                {
                    "nearby_road": {
                        "distance_yards": snapshot["roads"]["distance"],
                        "local_headings": road_headings,
                    }
                }
                if road_headings and not snapshot.get("transport")
                else {}
            ),
            **({"goal_hint": self.goal_hint} if self.goal_hint else {}),
            **({"confirmed_item_uses": confirmed_item_uses} if confirmed_item_uses else {}),
            **(
                self.scenario_skills.benchmark_observations(snapshot)
                if self.scenario_skills
                else {}
            ),
            **({"described_skill": self.described_skill} if self.described_skill else {}),
            "recently_stalled_skills": sorted(self.stalled_skills),
            "goal_success_condition": {
                "required_rewards": self.required_rewards,
                "confirmed_rewards": len(self.rewards),
                "satisfied": self._goal_satisfied(),
            },
            "quests_and_directions": current_quests[:4],
            "spellbook": [
                [
                    spell["id"],
                    spell["name"],
                    spell["power_cost"],
                    spell.get("ready"),
                    spell.get("max_range_yards"),
                ]
                for spell in spellbook[:14]
            ],
            "current_dialog": display_dialog,
            **visible_creatures,
            "visible_gameobjects_name_distance_type": gameobjects[:24],
            "visible_repairers": [
                {"name": unit["name"], "distance": unit["distance"]}
                for unit in snapshot["nearby"]
                if unit.get("can_repair") and unit.get("name")
            ][:8],
            "equipped_items": [
                {
                    key: item[key]
                    for key in (
                        "entry",
                        "slot",
                        "slot_name",
                        "name",
                        "durability",
                        "max_durability",
                    )
                    if key in item
                }
                for item in snapshot.get("equipment", ())
                if item
            ],
            "recent_actions": self.recent[-7:],
            "known_travel_destinations": _known_destinations(snapshot)[:16],
            "previously_seen_names": sorted(self.sightings)[-48:],
        }

    def _audit_model(self, kind: str, **data) -> None:
        self._audit(kind, run=self.run_number, decision_id=self._decision_id, **data)

    async def _reply(self, wakeup: PlannerWakeup, reply: ModelReply) -> None:
        pending = self._pending_reply
        ticket = next((c for c in wakeup.causes if c.kind == "step_ready"), None)
        if (
            pending is None
            or pending.done()
            or ticket is None
            or ticket.evidence.get("decision_id") != self._decision_id
        ):
            self.telemetry.record_action_result(reply.call_id, "superseded", "Expired decision")
            self._audit("reply_discarded", wakeup=wakeup.id, call_id=reply.call_id)
            return
        pending.set_result((wakeup, reply))

    def consultation_brief(self, snapshot):
        if self.blocker_ledger:
            brief = ground_brief(self.blocker_ledger.pending(), snapshot, self.skill_specs)
            if brief:
                return brief | _consultation_location(snapshot)
        return None

    def _local_choice(self, snapshot, observed_inputs, blocked, entries, authored=()):
        specs = {
            **self.skill_specs,
            **{
                card.ref.name: dict(
                    input_schema=card.inputs, defaults=card.defaults, tags=card.tags
                )
                for card in authored
                if card.ref.name not in self.skill_specs
                and not (card.trial_status and self.library.selection_blocked(card.ref))
            },
        }

        def effects(name):
            if name not in specs or name in blocked:
                return ()
            return self.library.describe(self.library.latest(name).ref).effects

        started = time.monotonic()
        self.search_map.observe(snapshot)
        selected, options = self.local_planner.choose(
            snapshot,
            entries,
            observed_inputs,
            effects,
            self.predictions.history.model
            if self.predictions and self.predictions.mode == "active"
            else None,
            sightings=self.sightings,
            recent=self.recent,
            specs=specs,
            blocked=blocked,
            assess_pull=self.survival.assess_pull if self.survival else None,
            assess_route=self.survival.assess_route
            if self.survival and self.predictions and self.predictions.mode == "active"
            else None,
            require_routes=True,
        )
        if self.local_planner.probe_request or self.local_planner.paths.pending:
            return None
        if self.predictions and selected:
            self.predictions.history.quest_intent = (
                "skill:" + selected.skill,
                selected.inputs,
                tuple(row["quest"] for row in options[0].get("quest_forecast", ())),
            )
        self.telemetry.set_plan_choices(options)
        if adventure := self.local_planner.adventure:
            progress = dict(**adventure.context, blockers=adventure.blockers)
            if any(b["reason"] == "no_xp_or_quest_progress" for b in adventure.blockers):
                progress.update(_consultation_location(snapshot))
            progress["t"] = round(time.time(), 3)
            brief = self.blocker_ledger.observe(progress)
            if self.advice:
                self.advice.ask(snapshot)
            if brief:
                self._audit("local_stall", **self.consultation_brief(snapshot))
            self._audit("local_progress", **progress)
        self._audit(
            "local_plan",
            deferred_pulls=[
                dict(skill=skill, target=guid, decision=decision)
                for (skill, guid), decision in self.local_planner.pull_assessments.items()
                if decision != "proceed"
            ],
            minilm=[
                dict(
                    quest=q,
                    score=round(v, 4),
                    accepted=v > self.local_planner.threshold,
                    skill=c["skill"],
                    target=c["target"],
                    guid=u.get("guid"),
                    item=c["item"],
                )
                for q, (v, c, u, _) in self.local_planner.matches.items()
            ],
            options=options,
            elapsed_ms=round((time.monotonic() - started) * 1000, 3),
        )
        if self.consultant:
            self.consultant.observe(snapshot, progress, dialog_actions=entries)
        return selected

    async def _decide(self, feedback: str, version: int) -> ModelReply | None:
        if not self.survival:
            return await self._request_decision(feedback, version)
        self._control("planner_request", version=version)
        request = asyncio.create_task(self._request_decision(feedback, version))
        try:
            acted = await self.survival.while_pending(request, self.scheduler, self.library)
            reply = await request
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        if acted and reply:
            self.telemetry.record_action_result(reply.call_id, "superseded", acted)
            self._control("decision_superseded", reason=acted, call_id=reply.call_id)
            return None
        return reply

    async def _request_decision(self, feedback: str, version: int) -> ModelReply | None:
        self._decision_id += 1
        self._pending_reply = asyncio.get_running_loop().create_future()
        if self.planner_admitted is not None:
            self.planner_admitted.clear()
        self.wakeups.request(
            WakeupCause(
                "step_ready",
                feedback[:250],
                {
                    "decision_id": self._decision_id,
                    "plan_version": version,
                },
            )
        )
        try:
            if self.planner_admitted is not None:
                await asyncio.wait_for(self.planner_admitted.wait(), self.planner_reply_timeout)
            wakeup, reply = await asyncio.wait_for(self._pending_reply, self.planner_reply_timeout)
        except TimeoutError:
            self._audit_model("planner_reply_timeout", trace=self.wakeups.trace[-4:])
            await self.wakeups.restart_request_worker()
            return None
        finally:
            self._pending_reply = None
        self._audit_model(
            "planner",
            wakeup=wakeup.id,
            call_id=reply.call_id,
            model=reply.model,
            usage=reply.usage,
            response=reply.content,
        )
        return reply

    def _stale_decision(self, before: dict, current: dict, version: int) -> str | None:
        if self.store.load().version != version:
            return "Work plan changed during inference."
        if before.get("journal_id") != current.get("journal_id"):
            return "The client reconnected."
        old = before.get("character") or {}
        new = current.get("character") or {}
        if any(old.get(k) != new.get(k) for k in ("guid", "alive", "ghost", "map_id")):
            return "Character, life or map changed during inference."
        if (
            getattr(self, "survival", None)
            and new.get("alive")
            and (
                (new.get("in_combat") and not old.get("in_combat"))
                or {u["guid"] for u in active_attackers(current)}
                - {u["guid"] for u in active_attackers(before)}
            )
        ):
            return "New attacker during inference. Check the encounter before proceeding."
        if current.get("event_sequence") != before.get("event_sequence") and self.player.events(
            ("resurrected", "spirit_released", "entered_world"), after=before.get("event_sequence")
        ):
            return "Life or session changed during inference."
        return None

    def _skill_card(self, ref: SkillRef):
        card = self.library.latest(ref.name) if ref.revision == "latest" else self.library.card(ref)
        if card.trial_status and self.library.selection_blocked(card.ref):
            raise ValueError("this skill revision is unavailable outside its trial")
        return card

    def _goal_satisfied(self) -> bool:
        return self.required_rewards is not None and len(self.rewards) >= self.required_rewards

    def _finish_if_satisfied(self) -> bool:
        self._observe_rewards()
        if self.completion_check and (reason := self.completion_check()) is not None:
            self._audit("goal_satisfied", reason=reason)
            self._finish_verified(reason)
            return True
        if not self._goal_satisfied():
            return False
        rewards = [reward["quest"] for reward in self.rewards.values()]
        reason = f"required quest rewards confirmed: {rewards}"
        self._audit("goal_satisfied", rewards=rewards, required=self.required_rewards)
        self._finish_verified(reason)
        return True

    def _finish_verified(self, reason: str) -> None:
        if self.learning is not None and not self.tracker.data["completed"]:
            self.episodes.record_success(self.player.snapshot(radius=RADIUS), {"reason": reason})
        self.tracker.finish(reason)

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
                "local_decisions": sum(record["kind"] == "local_plan" for record in records),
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

    async def _advance(self, step_id: str) -> PlanState:
        self._active_step_id = step_id
        try:
            if self.survival:
                step = self.store.load().current_step
                with self.survival.guarding(step.skill.name, step.inputs.get("target")):
                    return await self.runner.advance()
            return await self.runner.advance()
        finally:
            self._active_step_id = None

    async def run(self, *, max_decisions: int | None = 64) -> None:
        learning = self.learning.run() if self.learning is not None else nullcontext()
        waypoints = self.search_map.learning if self.search_map is not None else None
        episodes = nullcontext() if self.dreaming else self.episodes.watch()
        async with (
            self.memory.watch(
                self.player, self.memory_journal, on_events=self._remember_sighting_events
            ),
            self.advice.watch() if self.advice else nullcontext(),
            self.consultant.watch() if self.consultant else nullcontext(),
            self.encounters.watch(self.player) if self.encounters else nullcontext(),
            self.predictions.history.watch() if self.predictions else nullcontext(),
            learning,
            episodes,
            waypoints.run() if waypoints is not None else nullcontext(),
        ):
            try:
                await self._run(max_decisions=max_decisions)
            finally:
                self._control()
                # A final failed approach can invalidate a sighting after the last prompt.
                _write_json(self.memory_path, self.sightings)
                await asyncio.to_thread(
                    self.memory.observe_snapshot,
                    self.player.snapshot(radius=RADIUS),
                )

    async def _run(self, *, max_decisions: int | None) -> None:
        if self.local_planner:
            from .quest_ranker import CHECKPOINT, load

            score, threshold = load()
            self._audit("quest_ranker", checkpoint=CHECKPOINT, threshold=threshold)
        if self.store.load() is None:
            self.store.install(
                self.character,
                WorkPlan(
                    self.goal,
                    (
                        WorkStep(
                            "initial-observation",
                            SkillRef("wait", BUILTIN_SKILL_REVISION),
                            "observe",
                        ),
                    ),
                ),
            )
        else:
            before = self.store.load()
            if before is not None and before.outcome_unknown:
                after = await self._advance(before.current_step.id)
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
                if after.outcome_unknown and not before.current_step.skill.revision.startswith(
                    "authored-"
                ):
                    raise RuntimeError("could not reconcile the interrupted work step")

        inspected: set[SkillRef] = set()
        state_queries: set[StateInspection] = set()
        inspection_blocked = False
        inspection_rounds = 0
        inspection_started = None
        self.state_inspection = None
        self.inspection_answers.clear()
        repeated: list[dict] = []
        stalled_revisions: dict[str, str] = {}
        feedback = "Choose the first useful action."
        constrained_targets = frozenset()
        if self.recent:
            feedback = f"Continue after: {self.recent[-1]['action']} — {self.recent[-1]['result']}"
        if self._finish_if_satisfied():
            return
        decision_completed = False
        recovery_attempted = False
        async with self.wakeups if self.wakeups is not None else nullcontext():
            for _ in itertools.count() if max_decisions is None else range(max_decisions):
                if self._finish_if_satisfied():
                    return
                if self.learning is not None:
                    expired_trials = await asyncio.to_thread(
                        self.library.advance_workspace_trial_windows,
                        decision_completed=decision_completed,
                    )
                    for expired in expired_trials:
                        self._audit("skill_trial", **expired)
                    decision_completed = False
                if not await self.player.ensure_current_sight():
                    await asyncio.sleep(0.25)
                    continue
                snapshot = self.player.snapshot(radius=RADIUS)
                self.tracker.observe(snapshot)
                if self.tracker.data["deaths"] > self.death_budget:
                    raise RuntimeError("character death budget exceeded")
                character = snapshot["character"]
                if not character:
                    # During a transfer the local player can briefly disappear.
                    await asyncio.sleep(0.25)
                    continue
                if character["alive"]:
                    recovery_attempted = False
                    if self.survival and (
                        local := await self.survival.defend(self.scheduler, self.library)
                    ):
                        feedback = local
                        continue
                elif not character["ghost"]:
                    # A resurrection and a new death can both happen inside a single skill.
                    recovery_attempted = False
                    release = await self.scheduler.run(self.release_for_recovery)
                    self._audit("corpse_recovery", status=release.status, result=release.reason)
                    if release.status != "done":
                        await asyncio.sleep(1)
                    continue
                else:
                    # The corpse query can trail the first ghost snapshot on
                    # reconnect. Wait for its response before selecting a tactic.
                    if self.survival and not snapshot.get("corpse"):
                        for _ in range(20):
                            await asyncio.sleep(0.25)
                            snapshot = self.player.snapshot(radius=RADIUS)
                            character = snapshot["character"]
                            if not character.get("ghost") or snapshot.get("corpse"):
                                break
                        if not character.get("ghost"):
                            continue
                    # A cold model delegates the choice to the planner. After a
                    # failed local dispatch, give the planner the fresh evidence.
                    if self.survival and self.predictions and not recovery_attempted:
                        options = self._resurrection_options(snapshot)
                        methods = [
                            name
                            for name in RECOVERY_SKILLS
                            if (name == "recover_corpse" or options[name]["available"])
                        ]
                        with self.survival.standing("recover_corpse"):
                            method = self.predictions.recovery(snapshot, methods)
                        if method:
                            card = self.library.latest(method)
                            if card.trial_status in (None, "accepted"):
                                recovery_attempted = True
                                self._control(
                                    "local_tactic",
                                    action=method,
                                    revision=card.ref.revision,
                                    args={},
                                )
                                result = await self.scheduler.run(card.ref)
                                self._control(
                                    "local_result",
                                    action=method,
                                    result=result.reason,
                                    status=result.status,
                                )
                                feedback = result.reason or result.status
                                self.tracker.observe(self.player.snapshot(radius=RADIUS))
                                continue
                            # A pending trial needs the normal planner trial path.
                            self.predictions.history.staged = None
                ghost_choice = not character["alive"]
                dialog_choices_enabled = DIALOG_OPTION_SKILL in self.skill_specs
                observed_inputs = self._observed_selectors(snapshot)
                rejected = self.rejected_targets.active(snapshot, observed_inputs)
                schema_inputs = dict(observed_inputs)
                constrained_pairs = {
                    row.action
                    for row in rejected
                    # An unknown selector has no identities. It still has to
                    # constrain the next reply until a valid target appears.
                    if row.action in observed_inputs and row.field == observed_inputs[row.action][0]
                }
                for name in ENTITY_ACTIONS | constrained_pairs:
                    key, choices = observed_inputs.get(name, ("target", ()))
                    schema_inputs[name] = (
                        key,
                        target_schema_options(target_options(name, snapshot, choices)),
                    )
                self._deferred_pulls = (
                    self.survival.deferred_targets(snapshot) if self.survival else {}
                )
                turn_in_quests = sorted(snapshot["quest_log"])
                quest_names = quest_labels(snapshot)
                reward_offer = _reward_choice_offer(snapshot)
                reward_choice_quest = reward_offer.get("quest")
                authored = self.library.authored_cards()
                for card in authored:
                    name = card.ref.name
                    if name in stalled_revisions and stalled_revisions[name] != card.ref.revision:
                        self.stalled_skills -= {name}
                        stalled_revisions.pop(name)
                        repeated = [row for row in repeated if row["action"] != name]
                self.plateau = self._stalled_attempts(snapshot)
                stalled = set()
                if ghost_choice:
                    stalled = (
                        set(self.skill_specs) | {card.ref.name for card in authored}
                    ) - RECOVERY_SKILLS.keys()
                    options = self._resurrection_options(snapshot)
                    for method in ("spirit_heal", "recover_and_hearth"):
                        if not options[method]["available"]:
                            stalled.add(method)
                else:
                    stalled |= RECOVERY_SKILLS.keys()
                unavailable_actions = {}
                if self.town_survey and not self.town_survey.available(snapshot):
                    unavailable_actions["survey_services"] = "No local settlement to survey here."
                if self.dreaming and not any(
                    row.get("waypoint_id") for row in self.dream_candidates
                ):
                    unavailable_actions["scout_waypoint"] = "No suggested waypoint is active."
                if self.scenario_skills:
                    unavailable_actions.update(self.scenario_skills.unavailable_actions(snapshot))
                inspection_limit = (
                    inspection_blocked
                    or inspection_rounds >= INSPECTION_ROUNDS
                    or len(state_queries) >= INSPECTION_QUESTIONS
                    or (
                        inspection_started is not None
                        and time.monotonic() - inspection_started >= INSPECTION_SECONDS
                    )
                )
                inspection_sections = () if inspection_limit else self.inspection_sections
                version = self.store.load().version
                if self.local_planner is not None:
                    entries = [
                        row["call"]
                        for row in _dialog_entries(
                            snapshot,
                            snapshot.get("dialog") or {},
                            gossip_enabled=dialog_choices_enabled,
                        )
                    ]
                    if not await self.local_planner.prepare(
                        snapshot, self.sightings, score, threshold, entries
                    ):
                        continue
                    adventure = self.local_planner.adventure
                    if adventure and await adventure.inventory.preview(
                        self.player,
                        snapshot,
                        self.sightings,
                        bool(adventure.blocked_rewards),
                        bool(self.predictions and self.predictions.mode == "active"),
                    ):
                        continue
                    selected = self._local_choice(
                        snapshot,
                        observed_inputs,
                        stalled | unavailable_actions.keys(),
                        entries,
                        authored,
                    )
                    if selected is None:
                        if self.local_planner.probe_request or self.local_planner.paths.pending:
                            await self.local_planner.preview_moves(self.player)
                            continue
                        await asyncio.sleep(0.5)
                        continue
                    call_id = None
                    content = json.dumps({"skill": selected.skill, "inputs": selected.inputs})
                else:
                    self.response_schema = _planner_response_schema(
                        stalled
                        | unavailable_actions.keys()
                        | ({"inspect_state"} if not inspection_sections else set())
                        | ({"remember_social"} if inspection_limit else set())
                        | ({"finish"} if self.requires_evidence or ghost_choice else set()),
                        schema_inputs,
                        specs={
                            **self.skill_specs,
                            **{card.ref.name: {"input_schema": card.inputs} for card in authored},
                        },
                        inspection_sections=inspection_sections,
                        constrained_targets=constrained_targets | constrained_pairs,
                        turn_in_quests=turn_in_quests,
                        reward_choice_quest=reward_choice_quest,
                        quest_names=quest_names,
                        control=bool(self.survival),
                    )
                    reply = await self._decide(feedback, version)
                    if reply is None:
                        feedback = (
                            "Planner request expired or superseded. Choose from fresh observations."
                        )
                        continue
                    call_id, content = reply.call_id, reply.content
                decision_completed = True
                fresh = self.player.snapshot(radius=RADIUS)
                if stale := self._stale_decision(snapshot, fresh, version):
                    self.telemetry.record_action_result(call_id, "superseded", stale)
                    if self.survival:
                        self._control("decision_superseded", reason=stale, call_id=call_id)
                    else:
                        self._audit_model("decision_superseded", reason=stale)
                    feedback = stale
                    continue
                snapshot = fresh
                observed_inputs = self._observed_selectors(snapshot)
                turn_in_quests = sorted(snapshot["quest_log"])
                if self._finish_if_satisfied():
                    self.telemetry.record_action_result(
                        call_id, "superseded", "Goal verified while the planner was pending"
                    )
                    return
                try:
                    if self.survival:
                        raw = json.loads(content)
                        if not isinstance(raw, dict):
                            raise ValueError("Expected an object")
                        stance = raw.pop("stance", self.survival.policy)
                        if stance not in POLICIES:
                            raise ValueError("Invalid survival stance")
                        plan = decision(json.dumps(raw))
                    else:
                        plan = decision(content)
                except ValueError as exc:
                    feedback = f"Invalid planner decision: {exc}. Follow the skill JSON schema."
                    self.telemetry.record_action_result(call_id, "rejected", str(exc))
                    self._audit("invalid_action", reason=str(exc), response=content)
                    continue
                if plan.kind == "inspect_state":
                    queries = plan.inspection_batch
                    if (
                        inspection_limit
                        or any(query in state_queries for query in queries)
                        or len(set(queries)) != len(queries)
                        or len(state_queries) + len(queries) > INSPECTION_QUESTIONS
                    ):
                        inspection_blocked = True
                        feedback = (
                            "Use the inspection result already shown. Choose a gameplay skill."
                        )
                    elif any(query.section not in self.inspection_sections for query in queries):
                        feedback = "Unknown inspect_state section. Use one of the listed sections."
                    else:
                        if inspection_started is None:
                            inspection_started = time.monotonic()
                        inspection_rounds += 1
                        fresh = self.player.snapshot(radius=RADIUS)
                        for query in queries:
                            answer = await self.planner_context.answer_inspection(fresh, query)
                            self.inspection_answers.append(answer)
                            state_queries.add(query)
                            self._audit(
                                "state_inspection",
                                section=query.section,
                                match=query.match,
                                offset=query.offset,
                                matches=answer.matches,
                                round=inspection_rounds,
                            )
                        self.state_inspection = queries[-1]
                        self.telemetry.record_action_result(
                            call_id,
                            "done",
                            "Inspected " + ", ".join(query.section for query in queries),
                        )
                        feedback = "Use the inspection answers to take a skill or refine the query."
                        continue
                    self.telemetry.record_action_result(call_id, "rejected", feedback)
                    self._audit("invalid_action", reason=feedback, response=content)
                    continue
                if plan.kind == "remember_social":
                    if inspection_blocked:
                        feedback = "Choose a gameplay skill after recording the social memory."
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                    else:
                        try:
                            record = await asyncio.to_thread(
                                self.memory.remember_social,
                                **plan.inputs,
                            )
                        except ValueError as exc:
                            feedback = str(exc)
                            self.telemetry.record_action_result(call_id, "rejected", feedback)
                        else:
                            feedback = "Saved social memory with its original communication."
                            self.telemetry.record_action_result(call_id, "done", feedback)
                            self._audit("social_memory_saved", **record)
                        inspection_blocked = True
                    continue
                if plan.kind == "describe_skill":
                    try:
                        card = self._skill_card(plan.skill)
                    except (KeyError, ValueError) as exc:
                        feedback = f"Skill unavailable: {exc}"
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=str(exc), response=content)
                    else:
                        if card.ref in inspected:
                            self.telemetry.record_action_result(
                                call_id, "rejected", "Skill description already shown"
                            )
                            self._audit(
                                "skill_description_repeated",
                                skill=card.ref.name,
                                revision=card.ref.revision,
                            )
                            feedback = (
                                f"You already inspected {card.ref.name}@{card.ref.revision}. "
                                "Return a gameplay skill and inputs using the current observations."
                            )
                        else:
                            inspected.add(card.ref)
                            self.described_skill = card.to_dict()
                            self.telemetry.record_action_result(
                                call_id,
                                "done",
                                f"Described {card.ref.name}@{card.ref.revision}",
                            )
                            self._audit(
                                "skill_described", skill=card.ref.name, revision=card.ref.revision
                            )
                            feedback = (
                                f"The full card for {card.ref.name}@{card.ref.revision} is in "
                                "described_skill. Choose the next gameplay action."
                            )
                    continue
                self.described_skill = None
                if plan.kind == "finish":
                    if ghost_choice:
                        feedback = "Choose a resurrection action before finishing."
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                    if self.requires_evidence:
                        if self._finish_if_satisfied():
                            self.telemetry.record_action_result(call_id, "done", "Goal verified")
                            return
                        if self.required_rewards is not None:
                            feedback = (
                                f"Goal remains open: {len(self.rewards)} of "
                                f"{self.required_rewards} quest rewards confirmed. "
                                "Choose a gameplay action."
                            )
                        else:
                            feedback = "Completion evidence is missing. Choose a gameplay action."
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                    self.telemetry.record_action_result(call_id, "done", "Accepted finish")
                    self._audit("finished", reason=plan.reason)
                    self.tracker.finish(plan.reason)
                    return
                assert plan.kind == "skill" and plan.skill is not None
                try:
                    card = self._skill_card(plan.skill)
                    ref = card.ref
                    args = self._planner_skill_inputs(card, plan.inputs, quest_names)
                    reaction = self._reaction(plan.reaction, quest_names) if plan.reaction else None
                except (KeyError, ValueError) as exc:
                    feedback = f"Invalid skill or inputs: {exc}"
                    self.telemetry.record_action_result(call_id, "rejected", str(exc))
                    self._audit("invalid_action", reason=str(exc), response=content)
                    continue
                action = ref.name
                if (action in RECOVERY_SKILLS) != ghost_choice or (
                    ghost_choice and action in stalled
                ):
                    feedback = "Choose a currently available resurrection or gameplay action."
                    self.telemetry.record_action_result(call_id, "rejected", feedback)
                    self._audit("invalid_action", reason=feedback, response=content)
                    continue
                target = args.get("target")
                tagged_target = action == "loot" or (
                    action in MOB_TAG_ACTIONS and isinstance(target, str) and is_mob_tag(target)
                )
                if tagged_target:
                    fresh = self.player.snapshot(radius=RADIUS)
                    if action == "loot":
                        if self.local_planner is not None:
                            guid = next(
                                (
                                    u["guid"]
                                    for u in fresh["nearby"]
                                    if u["guid"] == target and is_loot_target(u)
                                ),
                                None,
                            )
                        else:
                            guid = self.mob_labels.resolve_loot(target, fresh)
                        self._audit("loot_tag_resolution", target=target, guid=guid)
                    else:
                        guid = self.mob_labels.resolve(target, fresh)
                        self._audit("mob_tag_resolution", action=action, tag=target, guid=guid)
                    if guid is None:
                        feedback = (
                            f"Loot target {target!r} is stale or unknown. Choose a current "
                            "loot_targets entry or move on if the intended source is gone."
                            if action == "loot"
                            else f"Mob tag {target!r} is stale or unknown. Choose a current tag."
                        )
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                    args["target"] = guid
                if action == "turn_in" and args["quest"] not in turn_in_quests:
                    feedback = "Turn in a quest from the current quest log."
                    self.telemetry.record_action_result(call_id, "rejected", feedback)
                    self._audit("invalid_action", reason=feedback, response=content)
                    continue
                if action == "talk":
                    fresh = self.player.snapshot(radius=RADIUS)
                    dialog = fresh.get("dialog") or {}
                    source = _dialog_source(fresh, dialog)
                    if (
                        source
                        and args["target"].casefold()
                        in (
                            (source.get("name") or "").casefold(),
                            source["guid"].casefold(),
                        )
                        and _dialog_entries(fresh, dialog, gossip_enabled=dialog_choices_enabled)
                    ):
                        feedback = "This conversation is open. Use an entry from current_dialog."
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                if action in OPTIONAL_ENTITY_ACTIONS and not self_target(
                    snapshot, args.get("target")
                ):
                    value = args["target"]
                    options = target_options(action, snapshot, ())
                    match = resolve_target(value, options)
                    if match.target is None:
                        feedback = f"{action} needs an observed target. {value!r} is not visible."
                        if match.identities:
                            feedback = (
                                f"{action} target {value!r} is ambiguous. Use an exact observed "
                                f"GUID: {', '.join(match.identities[:4])}."
                            )
                        self._reject_target(action, "target", value, snapshot, match, feedback)
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                    args["target"] = match.target
                if not tagged_target and (action in observed_inputs or action in ENTITY_ACTIONS):
                    key, allowed = observed_inputs.get(action, ("target", ()))
                    value = args.get(key)
                    input_type = card.inputs.get(key, {}).get("type")
                    # Canonicalize observed name/ID selectors before validation.
                    if (
                        key != "target"
                        and isinstance(value, str)
                        and isinstance(input_type, list)
                        and set(input_type) == {"integer", "string"}
                    ):
                        names = [name for name in allowed if isinstance(name, str)]
                        candidates = ranked_name_matches(value, ((name,) for name in names))
                        if len(candidates) == 1:
                            args[key] = value = names[candidates[0]]
                    target_match = None
                    if key in {"target", "destination"} and isinstance(value, str):
                        options = target_options(action, snapshot, allowed)
                        target_match = resolve_target(value, options)
                        matches_observation = target_match.target is not None
                        if matches_observation:
                            args[key] = target_match.target
                    else:
                        matches_observation = (
                            any(
                                isinstance(name, str)
                                and value.strip().casefold() == name.casefold()
                                for name in allowed
                            )
                            if isinstance(value, str)
                            else value in allowed
                        )
                    if not matches_observation:
                        if action != "turn_in" and target_match is None:
                            constrained_targets = constrained_targets | {action}
                        feedback = (
                            f"{action} cannot use {key} {value!r} in the current observations."
                        )
                        if target_match and target_match.identities:
                            choices = target_match.identities[:4]
                            if action in MOB_TAG_ACTIONS:
                                choices = tuple(
                                    self.mob_labels.tag_for(guid) or guid for guid in choices
                                )
                            feedback = (
                                f"{action} target {value!r} is ambiguous. Use an exact observed "
                                f"choice: {', '.join(choices)}."
                            )
                        elif action == "approach_known_target":
                            if isinstance(value, str) and any(
                                value.strip().casefold() == name.casefold()
                                for name in observed_inputs["travel_to_known_place"][1]
                            ):
                                feedback += " Use travel_to_known_place for it."
                            elif observed_inputs["follow_road_segment"][1]:
                                feedback += " For roads use follow_road_segment."
                            elif (
                                "explore_for" not in stalled
                                and self.search_map is not None
                                and self.search_map.matching_quest(snapshot, value) is not None
                            ):
                                feedback += " Use explore_for to search for this target."
                            else:
                                feedback += (
                                    " Use search_nearby for that target along the known bearing."
                                )
                        elif action == "travel_to_known_place":
                            feedback += (
                                " Follow a road or move_by_bearing to discover the destination."
                            )
                        elif action == "turn_in":
                            feedback += (
                                " Find the quest's recipient and observe their reward marker."
                            )
                        elif (
                            action == "loot"
                            and isinstance(value, str)
                            and combat_target(snapshot, value)
                        ):
                            feedback += " That target is alive. Loot a corpse or container."
                        elif allowed:
                            examples = ", ".join(repr(option) for option in allowed[:4])
                            feedback += f" Try an observed {key} such as {examples}."
                        else:
                            feedback += " Choose another skill until a valid target is observed."
                        if target_match is not None:
                            self._reject_target(
                                action, key, value, snapshot, target_match, feedback
                            )
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                if action in MOB_TAG_ACTIONS and not tagged_target:
                    unit = combat_target(snapshot, args["target"])
                    if unit is not None and (blocker := combat_target_blocker(unit)):
                        feedback = f"{unit.get('name') or unit['guid']} is {blocker}."
                        self._reject_target(
                            action,
                            "target",
                            target,
                            snapshot,
                            TargetMatch((unit["guid"],)),
                            feedback,
                        )
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                if action in unavailable_actions:
                    feedback = unavailable_actions[action]
                    self.telemetry.record_action_result(call_id, "rejected", feedback)
                    self._audit("invalid_action", reason=feedback, response=content)
                    continue
                advancing_reward_choice = (
                    action == "turn_in"
                    and args["quest"] == reward_choice_quest
                    and args.get("choice") is not None
                )
                if action == "turn_in" and args.get("choice") is not None:
                    fresh_offer = _reward_choice_offer(self.player.snapshot(radius=RADIUS))
                    if not advancing_reward_choice:
                        feedback = "Open the quest reward offer before choosing a reward."
                    elif (
                        fresh_offer.get("guid") != reward_offer["guid"]
                        or fresh_offer.get("quest") != reward_choice_quest
                        or [i for i, _ in fresh_offer["choices"]]
                        != [i for i, _ in reward_offer["choices"]]
                        or args["target"].casefold()
                        not in {
                            reward_offer["recipient"].casefold(),
                            reward_offer["guid"].casefold(),
                        }
                    ):
                        feedback = "That reward offer has changed. Check the current dialog."
                    else:
                        feedback = None
                    if feedback:
                        self.telemetry.record_action_result(call_id, "rejected", feedback)
                        self._audit("invalid_action", reason=feedback, response=content)
                        continue
                if self.survival and not ghost_choice:
                    self.survival.policy = stance
                if card.trial_status == "pending":
                    opening = await asyncio.to_thread(self.library.start_workspace_trial, ref)
                    if opening:
                        self._audit("skill_trial", **opening, inputs=args)
                    elif self.library.selection_blocked(ref):
                        feedback = "That revision was replaced. Choose from the current skill list."
                        self.telemetry.record_action_result(call_id, "superseded", feedback)
                        continue
                constrained_targets = frozenset()
                previous_snapshot = snapshot
                current = self.store.load()
                assert current is not None
                step_id = f"{snapshot['journal_id'][:8]}-{current.version}-{action}"
                self.store.install(
                    self.character,
                    WorkPlan(
                        self.goal,
                        (
                            WorkStep(
                                step_id,
                                ref,
                                "observe",
                                args,
                                max_attempts=(
                                    1
                                    if card.trial_status == "pending" or action in {"buy", "sell"}
                                    else 3
                                ),
                            ),
                        ),
                    ),
                    replace_after=current.version,
                )
                after = self.scheduler.sequence
                if reaction:
                    self._audit(
                        "reaction_armed",
                        action=action,
                        events=reaction.kinds,
                        match=plan.reaction.match,
                        skill=reaction.skill.name,
                        inputs=dict(reaction.inputs),
                    )
                self.telemetry.record_action_result(
                    call_id,
                    "running",
                    revision=ref.revision,
                )
                sample_trial = self.learning is not None or any(
                    c.ref.name == action and c.trial_status == "pending" for c in [card, *authored]
                )
                trial_before = (
                    self.player.snapshot(radius=RADIUS) if sample_trial else previous_snapshot
                )
                trial_started = time.monotonic()
                self.episodes.before_active_attempt = trial_before
                self.episodes.active_attempt = {
                    "action": action,
                    "revision": ref.revision,
                    "args": args,
                    "step_id": step_id,
                }
                try:
                    with self.scheduler.armed(reaction) if reaction else nullcontext():
                        result = await self._advance(step_id)
                        # Keep search and docking waits bounded so the planner can use
                        # new observations after each batch.
                        while (
                            card.trial_status != "pending"
                            and action
                            not in {
                                "move_by_bearing",
                                "scout_waypoint",
                                "explore_for",
                                "search_nearby",
                                "repair",
                                "wait_for_transport",
                            }
                            and result.status == "progress"
                            and not result.outcome_unknown
                        ):
                            if (
                                result.last_result is None
                                or result.last_result.status != "progress"
                            ):
                                break
                            advanced = await self._advance(step_id)
                            if advanced.version == result.version:
                                break
                            result = advanced
                except asyncio.CancelledError:
                    self.telemetry.record_action_result(call_id, "interrupted")
                    raise
                except Exception as exc:
                    self.telemetry.record_action_result(call_id, "failed", str(exc))
                    raise
                finally:
                    self.episodes.active_attempt = None
                reaction_effect = None
                if reaction:
                    records = [row for row in self.scheduler.trace if row["sequence"] > after]
                    self._audit("reaction_step", records=records)
                    completed = next(
                        (row for row in records if row["kind"] == "reaction_selected"), None
                    )
                    if completed:
                        outcome = next(
                            (
                                row
                                for row in reversed(records)
                                if row.get("invocation") == completed["invocation"]
                                and row["kind"] in {"reaction_finished", "skill_needs_replan"}
                            ),
                            None,
                        )
                        reaction_status = (
                            outcome.get("status", "needs_replan") if outcome else "interrupted"
                        )
                        reaction_effect = {
                            "skill": reaction.skill.name,
                            "inputs": completed["inputs"],
                            "status": reaction_status,
                            "succeeded": reaction_status == "done",
                            "reason": outcome.get("reason") if outcome else None,
                        }
                        self._audit(
                            "reaction_outcome",
                            **reaction_effect,
                            cause_sequence=completed["cause_sequence"],
                        )
                snapshot = self.player.snapshot(radius=RADIUS)
                trial_elapsed = time.monotonic() - trial_started
                self.tracker.observe(snapshot)
                skill_result = result.last_result
                interrupted_by_reaction = (
                    skill_result is not None and skill_result.reason == REACTION_INTERRUPTED
                )
                if skill_result is not None and skill_result.status != "done":
                    feedback = skill_result.reason or "local skill failed"
                else:
                    feedback = result.reason or result.status
                status = skill_result.status if skill_result else result.status
                interrupted = interrupted_by_reaction or (
                    skill_result is not None and skill_result.reason == SEARCH_COMBAT_STOP
                )
                contact = {}
                if skill_result and skill_result.reason in (SEARCH_COMBAT_STOP, CONTACT_STOP):
                    sources = _movement_contact(self.player, previous_snapshot, snapshot)
                    contact = {"observed_attackers": sources}
                    names = [unit["name"] or "unknown" for unit in sources]
                    feedback += " Observed attackers: " + (", ".join(names) or "unknown")
                if interrupted:
                    status = "interrupted"
                if interrupted_by_reaction:
                    feedback = "Reaction interrupted this action. Choose from fresh observations."
                self.telemetry.record_action_result(
                    call_id,
                    status,
                    feedback,
                    reaction=reaction_effect,
                )
                if self.local_planner and self.local_planner.adventure:
                    self.local_planner.adventure.observe_result(
                        action,
                        args,
                        previous_snapshot,
                        snapshot,
                        status,
                        feedback,
                        loot_events=self.player.events(
                            ("loot_opened",), after=previous_snapshot["event_sequence"]
                        )
                        if action == "loot" and self.advice
                        else None,
                    )
                latest = snapshot["character"]
                p = latest["position"]
                recent = {
                    "action": action,
                    "revision": ref.revision,
                    "args": args,
                    "result": feedback,
                    "status": status,
                    "position": [round(p["x"]), round(p["y"])] if p else None,
                    **contact,
                    **({"reaction": reaction_effect} if reaction_effect else {}),
                }
                if (
                    self.local_planner
                    and status in ("failed", "needs_replan")
                    and any(
                        event.get("result") == "no_path"
                        for event in self.player.events(
                            ("move_failed",), after=previous_snapshot["event_sequence"]
                        )
                    )
                ):
                    recent["no_path"] = True
                if self.observe_step is not None:
                    await self.observe_step(
                        {
                            **recent,
                            "before": previous_snapshot["character"],
                            "after": snapshot["character"],
                        }
                    )
                changed = _observations_changed(previous_snapshot, snapshot, action)
                if changed:
                    self.stalled_skills = frozenset()
                # A passive wait by itself does not buy another inspection budget.
                # Re-read the requested pages locally. Keep the prior answers and
                # their sequence numbers only while the results remain identical.
                idle_inspection = bool(
                    self.survival
                    and action == "wait"
                    and self.inspection_answers
                    and not changed
                    and not interrupted
                )
                if idle_inspection:
                    for old in self.inspection_answers:
                        current_answer = await self.planner_context.answer_inspection(
                            snapshot, old.query
                        )
                        if current_answer.matches != old.matches or current_answer.rows != old.rows:
                            idle_inspection = False
                            break
                if not idle_inspection:
                    state_queries.clear()
                    inspection_blocked = False
                    inspection_rounds = 0
                    inspection_started = None
                    self.inspection_answers.clear()
                    self.state_inspection = None
                gameplay_changed = _observations_changed(
                    previous_snapshot, snapshot, action, include_navigation=False
                )
                starter_failure = False
                waiting_for_reward = recent["status"] == WAITING_FOR_REWARD
                if gameplay_changed or waiting_for_reward or interrupted:
                    repeated.clear()
                else:
                    repeated.append(recent)
                    repeated = repeated[-7:]
                    repeatable_wait = (
                        action in RECOVERY_SKILLS
                        or action == "wait_for_transport"
                        or action == "wait"
                        and not self.professions
                        and not idle_inspection
                    )
                    same_failure = (
                        skill_result is not None
                        and skill_result.status == "needs_replan"
                        and sum(
                            row["action"] == action
                            and row["args"] == args
                            and row["result"] == feedback
                            for row in repeated
                        )
                        >= 3
                    )
                    if (
                        action not in self.stalled_skills
                        and not repeatable_wait
                        and (same_failure or repeated.count(recent) >= 3)
                    ):
                        self.stalled_skills = self.stalled_skills | {action}
                        stalled_revisions[action] = ref.revision
                        self._audit("skill_stalled", action=action, inputs=args, result=feedback)
                        starter_failure = same_failure and not ref.revision.startswith("authored-")
                        feedback = (
                            f"{action} repeatedly returned {feedback} without gameplay progress. "
                            "Compare predicted outcomes with the current observations."
                        )
                self.recent.append(recent)
                measured = self.scheduler.foreground_effects(ref, after)
                if self.advice:
                    self.advice.result(action, args, status, measured)
                if self.blocker_ledger:
                    self.blocker_ledger.step(recent)
                if self.consultant:
                    self.consultant.result(
                        action, args, status, measured, snapshot, previous_snapshot
                    )
                self.last_effects = (
                    {"action": action, "revision": ref.revision, "observations": measured}
                    if measured
                    else None
                )
                self._audit("step", **recent, effects=measured, gameplay_changed=gameplay_changed)
                observation = None
                # Each installed plan starts with no result. A reconciled step can
                # complete without executing, and completion resets its attempt counter.
                executed = skill_result is not None
                definition = (
                    self.library.authored_definition(ref)
                    if card.trial_status == "pending"
                    else None
                )
                hypothesis = definition.get("hypothesis") if definition else None
                if sample_trial and executed and not interrupted:
                    escape = None
                    if action == "retreat" or (
                        hypothesis and hypothesis["evidence"]["kind"] == "sustained_escape"
                    ):
                        escape = await capture_sustained_escape(self.player, trial_before, snapshot)
                    events = self.player.events(
                        TRIAL_EVENT_KINDS,
                        after=trial_before.get("event_sequence", 0),
                    )
                    observation = observe_trial(
                        trial_before,
                        snapshot,
                        args,
                        events,
                        trial_elapsed,
                        search_target,
                        status=recent["status"],
                        escape=escape,
                    )
                    if escape:
                        snapshot = self.player.snapshot(radius=RADIUS)
                        latest = snapshot["character"]
                        self.tracker.observe(snapshot)
                    if card.trial_status != "pending":
                        await asyncio.to_thread(
                            self.library.record_observation,
                            ref,
                            f"{self.run_number}:{step_id}",
                            args,
                            observation,
                        )
                assessment = None
                if hypothesis and observation is None:
                    evidence = None
                elif hypothesis:
                    assessment = await asyncio.to_thread(
                        self.library.compare_trial,
                        ref,
                        hypothesis,
                        args,
                        observation,
                    )
                    evidence = (
                        {"kind": "hypothesis_verified", **assessment}
                        if assessment["verdict"] == "improved"
                        else None
                    )
                elif self.progress_check is not None:
                    evidence = self.progress_check(trial_before, snapshot)
                elif action == "search_nearby" and card.trial_status == "pending":
                    target = search_target(snapshot, args["target"], args.get("target_kind", "any"))
                    evidence = (
                        {
                            "kind": "search_target_reached",
                            "guid": target["guid"],
                            "name": target.get("name"),
                            "distance": target["distance"],
                        }
                        if skill_result
                        and skill_result.status == "done"
                        and target
                        and target["distance"] <= 4
                        else None
                    )
                else:
                    events = self.player.events(
                        (
                            "area_discovered",
                            "crafted",
                            "quest_kill",
                            "quest_complete",
                            "quest_rewarded",
                            "spell_learned",
                            "item_equipped",
                            "item_bought",
                            "item_sold",
                            "items_repaired",
                        ),
                        after=trial_before.get("event_sequence", 0),
                    )
                    evidence = next(
                        (
                            event
                            for event in reversed(events)
                            if event.get("event_source", "").startswith("SMSG_")
                            or event["kind"] == "crafted"
                            and event.get("outputs")
                            or event["kind"] == "item_equipped"
                            and event.get("item")
                            or event["kind"] in {"item_bought", "item_sold"}
                            and event.get("count", 0) > 0
                            or event["kind"] == "items_repaired"
                            and event.get("repaired_count", 0) > 0
                        ),
                        None,
                    )
                if evidence is not None:
                    self.episodes.verified_progress(evidence)
                if self.survival:
                    self._control()
                measured_attempt = {**recent, "step_id": step_id}
                if observation:
                    measured_attempt["measurement"] = {
                        "metrics": observation["metrics"],
                        "targets": observation["targets"],
                        **({"escape": observation["escape"]} if observation.get("escape") else {}),
                    }
                self.episodes.record_attempt(measured_attempt, snapshot)
                if starter_failure:
                    self.episodes.record_starter_failure(snapshot, measured_attempt)
                if (
                    card.trial_status == "pending"
                    and executed
                    and not (waiting_for_reward or interrupted)
                ):
                    died = (trial_before["character"]["alive"] and not latest["alive"]) or any(
                        event.get("guid") == self.character
                        and event.get("health") == 0
                        and event.get("event_source", "").startswith("SMSG_")
                        for event in self.player.events(
                            ("unit_changed",),
                            after=trial_before.get("event_sequence", 0),
                        )
                    )
                    died = died or (observation is not None and not observation["alive"])
                    failed = (
                        hypothesis is None
                        and skill_result.status == "needs_replan"
                        and self.library.starter_card(action) is not None
                    )
                    if assessment is not None and evidence is not None and (died or failed):
                        assessment["verdict"] = "execution_failed"
                        evidence = None
                    status = await asyncio.to_thread(
                        self.library.assess_trial,
                        ref,
                        step_id,
                        died=died,
                        proof=evidence,
                        failed=failed,
                        assessment=assessment,
                    )
                    outcome = {
                        "skill": action,
                        "revision": ref.revision,
                        "status": status,
                        "evidence": evidence,
                        "died": died,
                        **({"comparison": assessment} if assessment else {}),
                    }
                    self._audit("skill_trial", **outcome)
                    if status in {"rejected", "insufficient_evidence"}:
                        # The library blocks this revision. A replacement with the same name
                        # must be selectable with the same inputs.
                        self.stalled_skills -= {action}
                        stalled_revisions.pop(action, None)
                        repeated = [row for row in repeated if row["action"] != action]
                    if status == "rejected":
                        self.episodes.record_trial_failure(
                            snapshot,
                            {
                                **outcome,
                                "args": args,
                                "step_id": step_id,
                                "action_status": recent["status"],
                                "result": recent["result"],
                            },
                        )
            if not self._finish_if_satisfied():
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
    inference: InferenceSettings | None,
    tokenizer_path: str | Path | None,
    account: str,
    password: str,
    character: str,
    state_dir: str | Path,
    goal: str,
    *,
    goal_hint: str | None = None,
    scenario_skills: tuple[str, ...] = (),
    scenario_counterpart: tuple[str, str] | None = None,
    observe_step: Callable[[dict], Awaitable[None]] | None = None,
    death_budget: int = 0,
    journal_path: str | Path | None = None,
    interrupt_after_accept: bool = False,
    required_rewards: int | None = None,
    max_decisions: int = 64,
    client_factory=None,
    profession_skills: bool = False,
    completion_check: Callable[[], str | None] | None = None,
    learning_inference: InferenceSettings | None = None,
    search_vision_inference: InferenceSettings | None = None,
    target_level: int | None = None,
) -> dict:
    """Run the local reward policy when inference is disabled."""
    local = inference is None
    if target_level is not None and (not local or required_rewards is not None or completion_check):
        raise ValueError("Choose a single local goal")
    if local and (learning_inference or search_vision_inference):
        raise ValueError("Local planning does not use inference backends")
    if not local and not tokenizer_path:
        raise ValueError("The inference planner requires a tokenizer")
    state = Path(state_dir).resolve()
    state.mkdir(parents=True, exist_ok=True)
    journal = Path(journal_path) if journal_path is not None else state / "client.jsonl"
    if client_factory is None:
        client = await _connect(settings, account, password, character, journal)
    else:
        client = await client_factory(journal)
    search_backend = search_vision_inference or learning_inference
    try:
        async with AgentTelemetry.session(client, settings.dashboard_url) as telemetry:
            player = PlayerAPI(client)
            if target_level is not None:

                def level_goal():
                    char = player.snapshot().get("character")
                    if char and char.get("level", 0) >= target_level:
                        return f"Reached level {target_level}"
                    return None

                completion_check = level_goal
                scenario_skills = (*VENDOR_SKILLS, DIALOG_OPTION_SKILL, "open_trainer", "train")
            baseline = QuestBaseline(
                player,
                None
                if local
                else OpenAICompatibleBackend(
                    inference, response_schema=lambda: baseline.response_schema
                ),
                None if local else QwenChatTokens(tokenizer_path),
                state,
                goal,
                local_planner=LocalQuestPlanner(sustained=target_level is not None)
                if local
                else None,
                survival=local,
                predictive_mode="active" if local else None,
                hierarchical_search=local,
                goal_hint=goal_hint,
                scenario_skills=scenario_skills,
                scenario_counterpart=scenario_counterpart,
                observe_step=observe_step,
                death_budget=death_budget,
                interrupt_after_accept=interrupt_after_accept,
                required_rewards=required_rewards,
                telemetry=telemetry,
                profession_skills=profession_skills,
                completion_check=completion_check,
                memory_journal=journal,
                learning_backends=(
                    (
                        OpenAICompatibleBackend(
                            learning_inference,
                            response_schema=REFLECTION_SCHEMA,
                        ),
                        OpenAICompatibleBackend(
                            learning_inference,
                            response_schema=WORKSPACE_SCHEMA,
                        ),
                    )
                    if learning_inference is not None
                    else None
                ),
                map_search_backend=OpenAICompatibleBackend(
                    search_backend,
                    response_schema=(
                        VISION_WAYPOINT_SCHEMA
                        if search_vision_inference is not None
                        else WAYPOINT_SCHEMA
                    ),
                )
                if search_backend is not None
                else None,
                player_view_search=search_vision_inference is not None,
            )
            try:
                await baseline.run(max_decisions=max_decisions)
            except BaseException as exc:
                baseline.tracker.fail(exc)
                with suppress(Exception):
                    _write_json(state / "report.json", baseline.report())
                raise
            report = baseline.report()
            _write_json(state / "report.json", report)
            return report
    finally:
        await client.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a quest baseline on a disposable character")
    parser.add_argument("--account", required=True)
    parser.add_argument("--character", required=True)
    parser.add_argument("--state-dir", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--goal")
    mode.add_argument(
        "--local", action="store_true", help="Earn a quest reward with inference disabled"
    )
    parser.add_argument("--goal-hint")
    parser.add_argument("--tokenizer", default=os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER"))
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--password-env", default="WOWSWARM_EVAL_PASSWORD")
    parser.add_argument("--interrupt-after-accept", action="store_true")
    parser.add_argument("--required-rewards", type=int)
    parser.add_argument("--target-level", type=int, help="Keep playing locally until this level")
    parser.add_argument("--max-decisions", type=int, default=64)
    parser.add_argument("--learning-model", default=os.getenv("WOWSWARM_LEARNING_MODEL"))
    parser.add_argument("--learning-url", default=os.getenv("WOWSWARM_LEARNING_INFERENCE_URL"))
    parser.add_argument("--search-vision-model", default=os.getenv("WOWSWARM_SEARCH_VISION_MODEL"))
    parser.add_argument("--search-vision-url", default=os.getenv("WOWSWARM_SEARCH_VISION_URL"))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.target_level is not None:
        if (
            not args.local
            or args.required_rewards is not None
            or args.goal_hint
            or not 2 <= args.target_level <= 60
        ):
            parser.error("--target-level needs --local, level 2 to 60 and no other goal")
        args.goal = f"Reach level {args.target_level}."
    elif args.local:
        if args.goal_hint:
            parser.error("--local does not take a goal hint")
        if args.required_rewards is None:
            args.required_rewards = 1
        args.goal = f"Earn {args.required_rewards} quest reward(s)."
    elif not args.tokenizer:
        parser.error("--tokenizer or WOWSWARM_BENCHMARK_TOKENIZER is required")
    password = os.environ.get(args.password_env)
    if not password:
        parser.error(f"set {args.password_env} to the disposable account password")
    inference = None if args.local else InferenceSettings.from_env()
    learning_inference = (
        replace(
            inference,
            model=args.learning_model,
            json_mode=True,
            base_url=args.learning_url or inference.base_url,
        )
        if inference and args.learning_model
        else None
    )
    report = asyncio.run(
        run_evaluation(
            ServerSettings.from_env(),
            inference,
            args.tokenizer,
            args.account,
            password,
            args.character,
            args.state_dir,
            args.goal,
            goal_hint=args.goal_hint,
            journal_path=args.journal,
            interrupt_after_accept=args.interrupt_after_accept,
            required_rewards=args.required_rewards,
            target_level=args.target_level,
            death_budget=10000 if args.target_level else 0,
            max_decisions=args.max_decisions,
            learning_inference=learning_inference,
            search_vision_inference=replace(
                inference,
                model=args.search_vision_model,
                json_mode=True,
                reasoning_effort="none",
                base_url=args.search_vision_url or inference.base_url,
            )
            if inference and args.search_vision_model
            else None,
        )
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
