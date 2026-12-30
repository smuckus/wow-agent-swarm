"""Background reflection, sandbox validation, and monitored skill publication."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from pathlib import Path

from wowswarm.client.events import ObservationEvent
from wowswarm.inference import InferenceError, ModelBackend
from wowswarm.inference.admission import AdmissionQueueFull
from wowswarm.reference.matching import numeric_reference

from .authoring import author_workspace, bind_authored, child_calls
from .context import quest_labels
from .encounters import EncounterContext
from .hypothesis import snapshot_proves_nearby
from .library import SkillLibrary, validate_skill_inputs
from .memory import AgentMemory, pending_quest_items
from .prediction import FEATURE_SCHEMA, proposed_feature
from .replay_protocol import SkillRef, SkillResult
from .skill_workspace import SkillWorkspace, SkillWorkspaceTrial
from .tactics import HOOKS, Forecasts

_LOG = logging.getLogger(__name__)
TACTIC_HELP = {
    "approach": "proceed or defer before pulling. rest recommends recovery to planner.",
    "defense": "fight or retreat on contact after promotion. Fight candidates have targets.",
    "continuation": "fight or retreat during combat. risk is projected loss. "
    "Inputs include health_fraction, target_hp, incoming_rate and outgoing_rate.",
    "escape": "Rank walkable exits. Inputs include route_yards, "
    "attacker_distance_gain, pull_pressure, exit_pressure, detour_fraction, climb. "
    "attacker_distance_gain means yards the PLAYER gains away from the nearest attacker, "
    "positive means farther away. Pressures increase with danger.",
    "exposure": "Score proceed versus defer for incidental hostiles when ranking candidate routes.",
    "search": "Rank walkable destinations with candidate.base and candidate.inputs.coverage.",
    "recovery": "Rank available resurrection skill names after promotion.",
    "reclaim": "Rank locations with candidate.inputs.reclaim_clearance in yards to hostiles.",
}
_REPEAT_WINDOW_SECONDS = 600
_RECURRENCE_HISTORY = 64
REFLECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "observation": {"type": "string", "maxLength": 240},
        "strategy": {"type": "string", "maxLength": 240},
        "event_sequences": {"type": "array", "items": {"type": "integer"}, "maxItems": 6},
        "author_skill": {"type": "boolean"},
        "revision_kind": {"enum": ["body", "tactic"]},
        "dependency_to_revise": {"type": ["string", "null"]},
        "feature": {"anyOf": [FEATURE_SCHEMA, {"type": "null"}]},
    },
    "required": ["observation", "strategy", "event_sequences", "author_skill"],
    "additionalProperties": False,
}


def _score_examples(hook):
    """Synthetic, unlabeled unit tests for a proposed rule. Never train on these."""
    examples = []
    for hp in (0.15, 0.9):
        pair = {}
        for i, key in enumerate(
            ("fight", "retreat") if hook == "continuation" else ("short", "long")
        ):
            risk = (0.7 if hp < 0.5 else 0.05) if not i else 0.35
            inputs = dict(
                health_fraction=hp,
                target_hp=0.75,
                attackers=1,
                incoming_rate=0.05,
                outgoing_rate=0.07,
            )
            if hook == "escape":
                inputs.update(
                    route_yards=15 + 12 * i,
                    attacker_distance_gain=7 + 12 * i,
                    exit_pressure=risk,
                    pull_pressure=risk,
                    detour_fraction=0.1 * i,
                    climb=i,
                )
            pair[key] = dict(
                candidate=dict(
                    name=("fight", "retreat")[i] if hook == "continuation" else "route",
                    inputs=inputs,
                    risk=risk if not i and hook == "continuation" else 0,
                    uncertainty=0.08,
                    starter=0.3 - risk,
                ),
                prediction=dict(
                    mean=dict(death=risk), support=dict(death=3), deviation=dict(death=0.2)
                ),
            )
        examples.append(pair)
    return examples


def _evidence(episode: dict, *, include_quest_state: bool = False) -> dict:
    """Keep the relevant client facts available for the two background calls."""

    def pick(row: dict, fields: str) -> dict:
        return {key: row[key] for key in fields.split() if key in row}

    snapshots = {}
    for key in ("observations", "observations_before_action"):
        if snapshot := episode.get(key):
            snapshots[key] = {
                "character": pick(
                    snapshot.get("character") or {},
                    "level class health max_health mana rage energy alive in_combat position "
                    "location money",
                ),
                "spellbook": [
                    pick(
                        row,
                        "name id ready direct_damage power_type power_cost "
                        "min_range_yards max_range_yards",
                    )
                    for row in snapshot.get("spellbook", [])
                    if not row.get("passive")
                ][:20],
                "nearby": [
                    pick(row, "name type level alive static_faction_reaction bearing distance")
                    for row in snapshot.get("nearby", [])[:12]
                ],
                "inventory": [
                    pick(row, "entry name count") for row in snapshot.get("inventory", [])[:18]
                ],
                "storage_capacity": snapshot.get("storage_capacity"),
                "equipment": [
                    pick(
                        row,
                        "slot_name name item_level durability max_durability broken "
                        "stat_bonuses damage resistances",
                    )
                    for row in snapshot.get("equipment", [])
                    if row
                ],
                "equipment_options": [
                    pick(
                        row,
                        "name slots eligibility blockers broken currently_equipped "
                        "stat_changes adds_slots",
                    )
                    for row in snapshot.get("equipment_options", [])[:5]
                ],
                "consumables": [
                    pick(row, "name carried effect usable_in_combat cooldown_ms base_heal blockers")
                    for row in snapshot.get("consumables", [])[:5]
                ],
                "quests": [
                    {
                        **pick(row, "title quest_level objective_text objectives"),
                        "details": (row.get("details") or row.get("text") or "")[:450],
                    }
                    for row in list(snapshot.get("quests", {}).values())[:3]
                ],
                "recipes": [
                    pick(row, "name missing_reagents outputs")
                    for row in snapshot.get("recipes", [])[:5]
                ],
                "professions": snapshot.get("professions", [])[:5],
            }
            if include_quest_state and "quest_log" in snapshot:
                log = {int(quest): row for quest, row in snapshot["quest_log"].items()}
                quests = {int(quest): row for quest, row in snapshot.get("quests", {}).items()}
                labels = quest_labels({**snapshot, "quest_log": log, "quests": quests})
                snapshots[key]["active_quest_log"] = [labels[quest] for quest in log][:8]
    events = episode.get("events", [])
    essential = [
        event
        for event in events
        if event.get("kind")
        in {
            "attack_started",
            "unit_changed",
            "cast_started",
            "spell_launched",
            "spell_miss",
            "melee",
            "spell_damage",
            "quest_rewarded",
            "quest_complete",
            "crafted",
            "area_discovered",
            "action_failed",
            "loot_opened",
            "item_received",
            "item_equipped",
            "item_bought",
            "item_sold",
            "items_repaired",
            "item_use_result",
            "spell_heal",
        }
    ]
    selected = {row["sequence"]: row for row in [*essential[-8:], *events[-10:]]}
    details = (
        "kind",
        "cycle",
        "active_attempt",
        "last_verified_progress",
        "goal_proof",
        "trial",
        "combat_baseline",
        "failed_attempt",
        "encounter",
    )
    return {
        **snapshots,
        **{key: episode[key] for key in details if key in episode},
        "attempts": episode.get("attempts", [])[-8:],
        "events": [
            pick(
                selected[key],
                "sequence kind event_source action name entry target attacker "
                "damage health level quest_id result reason spell position outputs item "
                "hits misses victim caster loot_source count slot_name repaired_count vendor "
                "item_name amount in_combat",
            )
            for key in sorted(selected)
        ],
    }


def _episode_attempt(episode: dict) -> dict:
    if trial := episode.get("trial"):
        return {**trial, "action": trial["skill"]}
    return (
        episode.get("failed_attempt")
        or episode.get("active_attempt")
        or (episode.get("attempts") or [{}])[-1]
    )


def _failure_loop(episode: dict) -> str | None:
    kind = episode.get("kind")
    if kind not in {"death", "action_cycle", "no_verified_progress", "starter_failed"}:
        return None
    snapshot = episode.get("observations") or {}
    character = snapshot.get("character") or {}
    location = character.get("location") or {}
    attempt = _episode_attempt(episode)

    def action_key(row):
        return json.dumps([row.get("action"), row.get("revision"), row.get("args")], sort_keys=True)

    if kind == "death":
        victim = character.get("guid")
        nearby = {row.get("guid"): row for row in snapshot.get("nearby", [])}
        attackers = {
            event.get("attacker") or event.get("caster")
            for event in episode.get("events", [])
            if event.get("kind") in {"melee", "spell_damage"}
            and (event.get("target") or event.get("victim")) == victim
        }
        threats = sorted(
            {
                (row.get("name") or str(row.get("entry")), row.get("level") or 0)
                for guid in attackers
                if guid and (row := nearby.get(guid))
            }
        )
        failure = threats or action_key(attempt)
    elif kind == "action_cycle":
        failure = sorted({action_key(row) for row in episode.get("cycle") or [attempt]})
    else:
        failure = action_key(attempt)
    return json.dumps(
        [
            kind,
            episode.get("goal"),
            character.get("map_id"),
            location.get("area_id"),
            episode.get("last_verified_progress"),
            failure,
        ],
        sort_keys=True,
    )


def _comparable_failure(episode: dict) -> str | None:
    kind = episode.get("kind")
    snapshot = episode.get("observations") or {}
    character = snapshot.get("character") or {}
    location = character.get("location") or {}
    region = [character.get("map_id"), location.get("area_id") or location.get("subzone")]
    if kind == "trial_failed":
        trial = episode.get("trial") or {}
        if (
            trial.get("status") != "rejected"
            or not trial.get("skill")
            or not (trial.get("revision") or "").startswith("authored-")
        ):
            return None
        # Bound the feedback loop across successive revisions of the same candidate.
        return json.dumps([kind, character.get("guid"), trial["skill"]])
    if kind == "death":
        encounter = episode.get("encounter") or {}
        choices = encounter.get("choices") or []
        choice = next(
            (row for row in choices if row.get("context", {}).get("phase") == "approach"),
            choices[0] if choices else {},
        )
        if choice.get("tactic") and choice.get("context"):
            context = EncounterContext(**choice["context"]).bucket()
            failure = [choice["tactic"], context]
        else:
            victim = character.get("guid")
            attackers = {
                row.get("attacker") or row.get("caster")
                for row in episode.get("events", ())
                if row.get("kind") in {"melee", "spell_damage"}
                and victim
                and (row.get("target") or row.get("victim")) == victim
                and (row.get("damage", 1) or 0) > 0
            } - {None}
            if not attackers:
                return None
            failure = [
                min(3, len(attackers)),
                sorted(
                    {
                        row["name"]
                        for row in snapshot.get("nearby", ())
                        if row.get("guid") in attackers and row.get("name")
                    }
                ),
            ]
    elif kind in {"action_cycle", "no_verified_progress", "starter_failed"}:
        rows = episode.get("cycle") or [_episode_attempt(episode)]
        actions = sorted(
            {
                (row["action"], row.get("revision") or "", row.get("status") or "")
                for row in rows
                if row.get("action")
            }
        )
        if not actions:
            return None
        failure = [actions, sorted(map(str, snapshot.get("quest_log", {})))]
    else:
        return None
    return json.dumps([kind, character.get("guid"), episode.get("goal"), region, failure])


@lru_cache(maxsize=1024)
def _episode_failure_loop(path: Path) -> str | None:
    # Capture writes episode files once. Cache only the signature, not the snapshot.
    return _failure_loop(json.loads(path.read_text()))


@lru_cache(maxsize=1024)
def _episode_recurrence(path: Path) -> tuple[str | None, float, str | None]:
    episode = json.loads(path.read_text())
    identity = (episode.get("encounter") or {}).get("id")
    snapshot = episode.get("observations") or {}
    if not identity and episode.get("kind") == "death" and snapshot.get("journal_id"):
        identity = f"{snapshot['journal_id']}:{snapshot.get('event_sequence')}"
    return (
        _comparable_failure(episode),
        episode.get("recorded_at") or path.stat().st_mtime,
        identity,
    )


def _write_learning_record(path: Path, record: dict) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(record, default=str, allow_nan=False) + "\n")
    pending.replace(path)


async def _reflect(
    backend: ModelBackend,
    goal: str,
    evidence: dict,
    cards: list[dict],
    *,
    allow_feature=False,
) -> dict:
    dependencies = {row["definition"]["name"] for row in evidence.get("authored_dependencies", [])}
    sequences = {event["sequence"] for event in evidence["events"]}
    focused = next(
        (
            row
            for row in evidence.get("quest_item_objectives", ())
            if row.get("matches_recent_attempts")
        ),
        None,
    )
    task = (
        "The focus is the stalled item in focused_item. Observation: give the actual clue and "
        "whether loot has confirmed it. Strategy: propose one short in-game test, naming "
        "the existing actions and what result to check. Phrase an unconfirmed source as "
        "possible, never as known. Stay on this item. Set author_skill false."
        if focused
        else "Address the observed blocker before proposing unrelated work."
    )
    if evidence.get("starter_revision"):
        task = (
            "Consider revising the named starter skill when the observed failure is due to "
            "its behavior. Keep its name and inputs so the next call can try your revision. "
            "Record a strategy instead if a missing external prerequisite explains the failure."
        )
        if evidence["starter_revision"]["name"] in HOOKS:
            task += (
                " You can revise how the skill ranks alternatives using private "
                "consequence forecasts. Fight can change when to continue or retreat. "
                "Retreat can select among walkable exits using path length, visible "
                "threats, distance gained and learned outcomes. For fight and retreat, "
                "set revision_kind to tactic to change these decisions or body for "
                "other changes such as rotations, casting and child calls."
            )
    if evidence.get("kind") == "trial_failed":
        task = (
            "Review the failed authored entry and the observed action result. If changing "
            "the implementation would address the failure, request a revision of that entry. "
            "Use the same public inputs. If the evidence is inconclusive or the failure came "
            "from a missing external prerequisite, record a strategy without rewriting it."
        )
    if evidence.get("kind") == "combat_trial":
        task = (
            "Compare the observed starter fights in combat_baseline. Propose a target-only "
            "rotation that tries a known combat ability under observed conditions. "
            "Use the spellbook and actual fight events, and set author_skill true for the trial. "
            "Only suggest an ability when its observed cost and target requirements permit it."
        )
    if evidence.get("death_attribution"):
        task = evidence["death_attribution"]
    if "active_quest_log" in evidence.get("observations", {}):
        task += (
            " Use active_quest_log to identify accepted quests. Offers do not establish progress."
        )
    if allow_feature:
        task += (
            " Optionally propose a feature if two observed factors together may predict a "
            "failure better. Choose their product or difference and the outcome to predict. "
            "This runs only as a private shadow test. Otherwise omit feature."
        )
    messages = [
        {
            "role": "system",
            "content": (
                "Reflect on one game episode. Separate player observations "
                "from a proposed strategy. "
                "Cite only real sequence numbers from allowed_event_sequences, or give an empty "
                "array if action results are the evidence. Set author_skill true "
                "only if a reusable skill can address the episode using "
                "player-visible state and existing actions. "
                "If choosing an existing skill already solves it, record a strategy without code. "
                f"{task} "
                "For a stalled quest item objective, connect the quest's wording to observed or "
                "remembered entities. Treat a possible source as a hypothesis and propose a small "
                "test using existing skills. Check actual loot and the carried objective count. "
                "One empty loot window cannot rule out a random drop. Only call a source confirmed "
                "when the evidence shows that item in that source's loot window. "
                "For a full inventory, an observed bag and empty bag slot "
                "allow equip without a slot. In a death episode, consider "
                "equipped gear and wear when the observations support it. "
                "Check the pre-action snapshot for a carried, ready consumable allowed in combat "
                "before proposing it. Treat whether it would have prevented "
                "the death as uncertain. Keep each sentence short. Propose only "
                "abilities the available skills can execute. "
                "Set dependency_to_revise only when one listed authored child needs to be revised "
                "with its parent. Otherwise use null."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "goal": goal,
                    "episode": evidence,
                    "allowed_event_sequences": sorted(sequences),
                    "available_skills": [card["name"] for card in cards],
                    **({"focused_item": focused} if focused else {}),
                }
            ),
        },
    ]
    for attempt in range(2):
        reply = await backend.complete(messages, max_tokens=500)
        try:
            reflection = json.loads(reply.content)
            if (
                not isinstance(reflection, dict)
                or not set(REFLECTION_SCHEMA["required"]) <= reflection.keys()
                or not reflection.keys() <= REFLECTION_SCHEMA["properties"].keys()
                or (
                    reflection.get("dependency_to_revise") is not None
                    and (
                        not isinstance(reflection["dependency_to_revise"], str)
                        or reflection["dependency_to_revise"] not in dependencies
                        or not reflection["author_skill"]
                    )
                )
                or reflection.get("revision_kind", "body") not in ("body", "tactic")
                or type(reflection["author_skill"]) is not bool
                or (focused is not None and reflection["author_skill"])
                or any(
                    not isinstance(reflection[key], str)
                    or not 1 <= len(reflection[key].strip()) <= 240
                    for key in ("observation", "strategy")
                )
                or not isinstance(reflection["event_sequences"], list)
                or len(reflection["event_sequences"]) > 6
                or any(
                    type(sequence) is not int or sequence not in sequences
                    for sequence in reflection["event_sequences"]
                )
            ):
                raise ValueError("reflection did not match the available evidence")
            if reflection.get("feature") is not None:
                proposed_feature(reflection["feature"])
            return reflection
        except ValueError:
            if attempt:
                raise
            messages.extend(
                (
                    {"role": "assistant", "content": reply.content},
                    {
                        "role": "user",
                        "content": (
                            "Use the schema fields. Cite exact numbers from "
                            "allowed_event_sequences. Use an empty array when unsure. " + task
                        ),
                    },
                )
            )


class _DryRun:
    cause = None

    def __init__(self, library, snapshot, events, inputs, workspace, calls=None, model=None):
        self.model = model
        self.predict = Forecasts(model, inputs).read
        self.library = library
        self.observations = snapshot
        self.events = events
        self.inputs = inputs
        self.workspace = workspace
        self.calls = calls if calls is not None else []

    def snapshot(self, **_options):
        return self.observations

    async def watch_call(self, ref, condition, kinds, args):
        if len(self.calls) >= 128:
            raise ValueError("candidate exceeded the sandbox child-call limit")
        linked = self.workspace.get(ref)
        if linked:
            starter = self.library.starter_card(ref.name)
            validated = validate_skill_inputs(
                ref.name,
                linked["input_schema"],
                args,
                starter.defaults if starter else {},
            )
        else:
            validated = self.library.validate_inputs(ref, args)
        if condition is not None:
            if condition(self.observations, None):
                return SkillResult("needs_replan", "child_watch_matched"), True, None
            for event in self.events:
                if (kinds is None or event.kind in kinds) and condition(self.observations, event):
                    return SkillResult("needs_replan", "child_watch_matched"), True, event
        self.calls.append({"skill": ref.name, "revision": ref.revision, "inputs": validated})
        if linked:
            child = _DryRun(
                self.library,
                self.observations,
                self.events,
                validated,
                self.workspace,
                self.calls,
                self.model,
            )
            result = await bind_authored(linked).run(child)
            return result, False, None
        return SkillResult("done", "simulated child result"), False, None


async def _validate_candidate(
    library: SkillLibrary,
    programs: dict[SkillRef, dict],
    entry: SkillRef,
    episode: dict,
    *,
    edited_skills: set[str],
    model=None,
) -> dict:
    """Exercise the proposed program on recorded state without binding live actions."""
    program = programs[entry]
    schema = program["input_schema"]
    starter = library.starter_card(entry.name)
    defaults = starter.defaults if starter else {}
    sources = [
        episode.get("trial"),
        episode.get("failed_attempt"),
        episode.get("active_attempt"),
        *reversed(episode.get("attempts", [])),
    ]
    for attempt in [row for row in sources if row and "args" in row] + [{}]:
        args = {key: value for key, value in attempt.get("args", {}).items() if key in schema}
        try:
            args = {**defaults, **validate_skill_inputs(entry.name, schema, args, defaults)}
        except ValueError:
            continue
        break
    else:
        raise ValueError("episode has no matching inputs for a sandbox trial")
    before = episode.get("observations_before_action") or episode.get("observations") or {}
    events = [
        ObservationEvent.from_entry(row)
        for row in episode.get("events", [])
        if row["sequence"] > before.get("event_sequence", 0)
    ]
    context = _DryRun(library, before, events, args, programs, model=model)
    result = await bind_authored(program).run(context)
    exercised = {entry.name} | {
        call["skill"] for call in context.calls if call["revision"] == entry.revision
    }
    if edited_skills - exercised:
        raise ValueError("the episode did not exercise every edited skill")
    if not context.calls:
        hypothesis = program.get("hypothesis")
        if not (
            hypothesis
            and result.status == "done"
            and snapshot_proves_nearby(hypothesis["evidence"], args, before)
        ):
            raise ValueError(
                "The recorded path performed no child calls and did not prove its declared "
                "read-only effect. Conditions must evaluate to true, not a list. For an "
                "already-visible target, check its name and distance and return done."
            )
    if episode.get("kind") == "combat_trial":
        book = before.get("spellbook", ())
        for call in context.calls:
            if call["skill"] != "cast":
                continue
            selector = call["inputs"].get("spell")
            number = numeric_reference(selector)
            matching = [
                row
                for row in book
                if (
                    row["id"] == number
                    if number is not None
                    else row["name"].casefold() == str(selector).strip().casefold()
                )
            ]
            if matching and not any(spell.get("ready") for spell in matching):
                raise ValueError(
                    f"The recorded opening snapshot has {selector!r} unready, but the "
                    "skill invokes cast in that state. Guard the cast itself behind a "
                    "readiness condition that is tested on live observations."
                )
    return {"result": result.status, "calls": context.calls}


class LearningLoop:
    """Consume durable episodes outside the gameplay and planner hot paths."""

    def __init__(
        self,
        episodes: Path,
        library: SkillLibrary,
        reflector: ModelBackend,
        author: ModelBackend,
        *,
        memory: AgentMemory | None = None,
        prioritize_recent: bool = False,
        recurring_only: bool = False,
        prediction_model=None,
    ):
        self.prediction_model = prediction_model
        self.propose_feature = None
        self.episodes = episodes
        self.outputs = episodes.parent / "learning"
        self.library = library
        self.reflector = reflector
        self.author = author
        self.memory = memory
        self.prioritize_recent = prioritize_recent
        self.recurring_only = recurring_only
        self.workspace = SkillWorkspace(episodes.parent / "skill-workspace.git", library)
        self.latest_reflection = self._load_latest_reflection()

    def _load_latest_reflection(self) -> dict | None:
        for path in sorted(self.outputs.glob("*.json"), reverse=True):
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if record.get("reflection"):
                return {"episode": record["episode"], **record["reflection"]}
        return None

    @asynccontextmanager
    async def run(self):
        stop = asyncio.Event()
        task = asyncio.create_task(self._work(stop), name="learning-loop")
        try:
            try:
                yield
            except BaseException:
                # Episode files are durable. Restart from them without draining the queue.
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            else:
                stop.set()
                try:
                    await task
                except (OSError, sqlite3.Error):
                    _LOG.exception("Learning worker stopped")
        finally:
            self._report_activity("", "")

    def _pending(self) -> list[tuple[Path, dict | None]]:
        ready = []
        latest_deferred = None
        recent_loops = {}
        now = time.time()
        for path in sorted(self.episodes.glob("*.json")):
            output = self.outputs / path.name
            if not output.exists():
                ready.append((path, None))
                continue
            record = json.loads(output.read_text())
            status = record.get("status")
            if (
                (loop := record.get("failure_loop"))
                and record.get("processed_at", 0) > now - _REPEAT_WINDOW_SECONDS
                and (
                    not self.recurring_only
                    or status not in {"awaiting_recurrence", "waiting_for_admission", "recorded"}
                )
            ):
                recent_loops[loop] = path.name
            if status == "deferred":
                latest_deferred = (path, record)
            elif status == "waiting_for_admission" and record["retry_at"] <= now:
                ready.append((path, record))
        if self.prioritize_recent or self.recurring_only:
            ready = self._coalesce(ready, recent_loops)
            rejected_trials = [
                row
                for row in ready
                if row[0].name.endswith(("-trial_failed.json", "-starter_failed.json"))
            ]
            if rejected_trials:
                return rejected_trials[-1:]
            return [latest_deferred] if latest_deferred else ready[-1:]
        return [latest_deferred, *ready] if latest_deferred else ready

    def _coalesce(self, ready, recent_loops):
        groups = {}
        remaining = []
        for path, previous in reversed(ready):
            if previous is not None:
                remaining.append((path, previous))
                continue
            try:
                loop = (
                    _episode_recurrence(path)[0]
                    if self.recurring_only
                    else _episode_failure_loop(path)
                )
            except (OSError, KeyError, TypeError, ValueError):
                remaining.append((path, previous))
                continue
            if loop is None:
                remaining.append((path, previous))
                continue
            if representative := recent_loops.get(loop):
                self._mark_coalesced(path, representative)
                continue
            groups.setdefault(loop, []).append(path)

        for loop, paths in groups.items():
            representative, *duplicates = paths
            # Keep the newest full evidence. Write duplicate markers only once that
            # representative actually reaches the worker.
            remaining.append(
                (
                    representative,
                    {
                        "failure_loop": loop,
                        "coalesced_episodes": [path.name for path in duplicates],
                    },
                )
            )
        return sorted(remaining)

    def _mark_coalesced(self, path: Path, representative: str) -> None:
        _write_learning_record(
            self.outputs / path.name,
            {
                "episode": path.name,
                "status": "coalesced",
                "representative": representative,
            },
        )

    async def _work(self, stop: asyncio.Event):
        self.outputs.mkdir(parents=True, exist_ok=True)
        while True:
            pending = await asyncio.to_thread(self._pending)
            for path, previous_record in pending:
                await self._process(path, previous_record)
            if stop.is_set() and (not pending or self.prioritize_recent or self.recurring_only):
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)

    def _previous_revision(self, episode: dict) -> dict:
        if self.recurring_only and episode.get("kind") == "death":
            # A death can follow an earlier route or commitment. The current skill,
            # even if known, supplies timing rather than attribution.
            return {}
        used = _episode_attempt(episode)
        revision = used.get("revision") or ""
        if not revision.startswith("authored-"):
            action = used.get("action")
            if (
                action
                and (
                    episode.get("kind") in {"death", "starter_failed"}
                    or episode.get("kind") in {"action_cycle", "no_verified_progress"}
                    and used.get("status") == "needs_replan"
                )
                and (starter := self.library.starter_card(action))
            ):
                return {
                    "starter_revision": {
                        "name": action,
                        "revision": revision or starter.ref.revision,
                        "inputs": starter.inputs,
                    }
                }
            return {}
        parent = self.library.authored_definition(SkillRef(used["action"], revision))
        if parent is None:
            return {}
        dependencies = []
        seen = set()
        for call in child_calls(parent["body"]):
            ref = SkillRef(call["skill"], call["revision"])
            if ref.name in seen:
                continue
            if ref.revision != revision and self.library.trial_status(ref) in (
                "pending",
                "rejected",
                "expired_untested",
                "expired_inconclusive",
                "insufficient_evidence",
            ):
                continue
            if child := self.library.authored_definition(ref):
                dependencies.append({"revision": ref.revision, "definition": child})
                seen.add(ref.name)
                if len(dependencies) == 4:
                    break
        return {
            "previous_authored_revision": {"revision": revision, "definition": parent},
            "authored_dependencies": dependencies,
        }

    async def _draft(
        self,
        path: Path,
        evidence: dict,
        episode: dict,
        cards: list[dict],
        rejected_drafts: list[dict],
    ) -> tuple[dict, SkillWorkspaceTrial, dict]:
        previous = evidence["episode"].get("previous_authored_revision", {}).get("definition")
        starter_revision = evidence["episode"].get("starter_revision")
        revision_entry = previous if episode.get("kind") == "trial_failed" else None
        if starter_revision:
            name = starter_revision["name"]
            evidence = {
                **evidence,
                "revision_task": (
                    f"Revise the shipped {name} under the same name and use it as entry_skill. "
                    "It inherits the public inputs. A child call to its own name invokes the "
                    "shipped implementation."
                ),
            }
            if name == "retreat":
                evidence["revision_task"] += (
                    " Use sustained_escape evidence. Start from the recorded danger and use "
                    "an observable route or action that could leave combat safely. A live "
                    "witness checks survival and five seconds clear of combat after return."
                )
        if revision_entry:
            name = revision_entry["name"]
            evidence = {
                **evidence,
                "revision_task": (
                    f"Revise {name} and use it as the trial entry. Keep its public input schema. "
                    "Change the smallest part of the implementation that addresses the "
                    "recorded failure. Use player-visible state and verify the effect "
                    "before reporting success. Include any needed unpublished dependencies "
                    "from the prior revision in edits."
                ),
            }
        if child_name := evidence["reflection"].get("dependency_to_revise"):
            parent = evidence["episode"]["previous_authored_revision"]["definition"]["name"]
            evidence = {
                **evidence,
                "revision_task": (
                    f"Revise {child_name} and use {parent} as the trial entry. The parent "
                    "automatically sees the child edit inside the new commit. Include the "
                    "parent in edits if it is absent from existing_authored_entries or its "
                    "implementation needs to change. Preserve its public input schema."
                ),
            }
        combat_trial = episode.get("kind") == "combat_trial"
        previous_combat = (
            evidence["episode"].get("previous_authored_revision") if combat_trial else None
        )
        combat_entry = previous_combat["definition"]["name"] if previous_combat else None
        if combat_trial:
            evidence = {
                **evidence,
                "combat_trial_requirements": (
                    "Use one required string input named target. Compose engage, cast and fight "
                    "with conditions on observed resources and spell readiness. Use only a spell "
                    "in the supplied spellbook. In the spellbook power_cost and character.rage "
                    "are both in raw units. Use fight to verify the enemy was defeated. "
                    "If a cast is unavailable or rejected, continue safely with the starter. "
                    "Keep the target parameterized. A single conditional ability is sufficient. "
                    "Use engage or fight for basic attacks. Do not cast Attack as a spell."
                ),
            }
            if combat_entry:
                evidence["revision_task"] = (
                    f"Revise {combat_entry} and use it as the trial entry. Fix the observed "
                    "failed cast in that revision. A watch on cast cannot delay the cast. "
                    "Read live readiness or use a resource lower bound, not exact equality. "
                    "You can watch a bounded wait while basic attacks continue, then cast "
                    "and finish the fight in the watch branch. Preserve a starter fallback "
                    "for a rejected cast. Only claim the ability landed if live evidence proves it."
                )
            combat_children = {"engage", "cast", "fight", "wait", "retreat"}
            cards = [row for row in cards if row["name"] in combat_children]

        async def check_workspace(proposal):
            nonlocal candidate, sandbox
            if child_name and (
                proposal["entry_skill"] != parent
                or not any(edit["name"] == child_name for edit in proposal["edits"])
            ):
                raise ValueError(f"Revise {child_name} and use {parent} as the entry_skill")
            if starter_revision and proposal["entry_skill"] != starter_revision["name"]:
                raise ValueError(f"Revise {starter_revision['name']} as the entry_skill")
            if starter_revision or previous and previous.get("hypothesis"):
                entry_edit = next(
                    (edit for edit in proposal["edits"] if edit["name"] == proposal["entry_skill"]),
                    None,
                )
                if not entry_edit or not entry_edit.get("hypothesis"):
                    raise ValueError("Include a measurable hypothesis on the revised entry")
            if revision_entry:
                name = revision_entry["name"]
                if proposal["entry_skill"] != name:
                    raise ValueError(f"Revise {name} as the entry_skill")
                edit = next((row for row in proposal["edits"] if row["name"] == name), None)
                if edit is not None and edit["input_schema"] != revision_entry["input_schema"]:
                    raise ValueError(f"Keep the existing input_schema for {name}")
            if combat_trial:
                if combat_entry and proposal["entry_skill"] != combat_entry:
                    raise ValueError(f"Revise {combat_entry} as the entry_skill")
                entry = next(
                    (edit for edit in proposal["edits"] if edit["name"] == proposal["entry_skill"]),
                    None,
                )
                if entry is None or set(entry["input_schema"]) != {"target"}:
                    raise ValueError("the combat trial requires a target-only entry edit")
                casts = [call for call in child_calls(entry["body"]) if call["skill"] == "cast"]
                if not casts:
                    raise ValueError("the new combat entry must contain a conditional cast")
                if any(call["inputs"].get("spell") in (6603, "6603", "Attack") for call in casts):
                    raise ValueError("Use engage or fight for basic attacks. Do not cast Attack.")
                if any(
                    step.get("call", {}).get("skill") == "cast" and "watch" in step
                    for step in entry["body"]
                ):
                    raise ValueError(
                        "A readiness watch belongs on a wait call. A watch on cast either "
                        "starts the cast immediately or interrupts it when the condition is met."
                    )
            self._report_activity(path.name, "validating")
            try:
                candidate = await asyncio.to_thread(
                    self.workspace.prepare,
                    proposal["edits"],
                    proposal["entry_skill"],
                    path.name,
                )
                sandbox = await _validate_candidate(
                    self.library,
                    candidate.programs,
                    candidate.entry,
                    episode,
                    edited_skills={edit["name"] for edit in proposal["edits"]},
                    model=self.prediction_model,
                )
            except (ValueError, KeyError) as exc:
                self._report_activity(path.name, "authoring")
                raise ValueError(f"Workspace or sandbox validation: {exc}") from exc

        owner = (starter_revision or previous or {}).get("name")
        if owner:
            evidence["tactic_contract"] = {
                "instructions": (
                    "Attach tactics e.g. "
                    '{"continuation":{"score":"starter-risk if name == \'fight\' else starter"}}. '
                    "Call the shipped skill in body. Highest Python expression wins. Use "
                    "bare names death, support, xp, health_change, seconds, work, risk, name, "
                    "starter or input names with + - * comparisons and X if TEST else Y. "
                    "Missing variables are None. No calls or attributes."
                ),
                "hooks": {key: TACTIC_HELP[key] for key in (*HOOKS.get(owner, ()), "exposure")},
            }
        if (
            starter_revision
            and owner in ("fight", "retreat")
            and self.recurring_only
            and evidence["reflection"].get("revision_kind", "tactic") == "tactic"
            and episode.get("kind") == "starter_failed"
        ):
            hook = "escape" if owner == "retreat" else "continuation"
            proof = (
                {"kind": "sustained_escape"}
                if owner == "retreat"
                else {
                    "kind": "event",
                    "event": "target_defeated",
                    "field": "target",
                    "input": "target",
                }
            )
            opening = evidence["episode"].get("observations_before_action", {})
            evidence = {
                "tactic_task": {
                    "skill": owner,
                    "hook": hook,
                    "observed": evidence["reflection"]["observation"],
                    "opening": opening.get("character"),
                    "result": evidence["episode"].get("failed_attempt", {}).get("result"),
                    "decision": TACTIC_HELP[hook],
                    "prediction": "death is the private forecast for each option. "
                    "Missing data uses the starter. Health is the same for both choices.",
                    "proof": proof,
                    "examples": _score_examples(hook),
                }
            }
        candidate = sandbox = None
        starters = await asyncio.to_thread(self.library.starter_cards)
        candidates = {card["name"] for card in cards}
        proposal = await author_workspace(
            self.author,
            goal=episode["goal"],
            evidence=evidence,
            skills=cards,
            reserved_names=await asyncio.to_thread(self.library.built_in_names) - starters.keys(),
            starter_inputs={
                name: card.inputs for name, card in starters.items() if name in candidates
            },
            existing_entries=await asyncio.to_thread(self.workspace.entry_names),
            rejected_drafts=rejected_drafts,
            check_workspace=check_workspace,
        )
        assert candidate is not None and sandbox is not None
        if "expected" in proposal:
            sandbox["expected"] = proposal["expected"]
        return proposal, candidate, sandbox

    def _candidate_children(self, episode: dict, previous: dict | None = None) -> list[dict]:
        attempts = [_episode_attempt(episode), *reversed(episode.get("attempts", []))]
        cards = {}
        if previous and (entry := previous.get("previous_authored_revision")):
            for call in child_calls(entry["definition"]["body"]):
                name = call["skill"]
                if name not in cards:
                    with suppress(KeyError):
                        cards[name] = self.library.latest(name)
        for attempt in attempts:
            action = attempt.get("action")
            if action and action not in cards:
                with suppress(KeyError):
                    cards[action] = self.library.latest(action)
        if episode.get("kind") == "combat_trial":
            for action in ("engage", "cast", "fight", "wait", "retreat"):
                cards.setdefault(action, self.library.latest(action))
        for card in self.library.find_skills(episode["goal"], limit=20, include_unmatched=True):
            cards.setdefault(card.ref.name, card)
        return [
            {
                "name": card.ref.name,
                "description": card.description,
                "inputs": card.inputs,
                "defaults": card.defaults,
            }
            for card in list(cards.values())[:20]
        ]

    def _related_episodes(self, path: Path, episode: dict) -> list[dict]:
        if self.memory is None:
            return []
        self.memory.index_episodes()
        attempt = episode.get("active_attempt")
        if not attempt and (not self.recurring_only or episode.get("kind") != "death"):
            attempt = (episode.get("attempts") or [{}])[-1]
        attempt = attempt or {}
        terms = f"{episode['goal']} {episode.get('kind', '')} {attempt.get('action', '')}"
        _, rows = self.memory.search("episode", terms, automatic=True, limit=3)
        return [
            {
                "kind": row["kind"],
                "goal": row["data"]["goal"],
                "reflection": row["data"].get("reflection"),
                "actions": row["data"]["actions"][-2:],
                "source": row["source"],
            }
            for row in rows
            if row["key"] != path.name
        ][:2]

    def _comparisons(self, path: Path) -> list[Path]:
        signature, recorded_at, encounter = _episode_recurrence(path)
        if signature is None:
            return []
        matches = []
        counted = {encounter} if encounter else set()
        for other in sorted(self.episodes.glob("*.json"), reverse=True)[:_RECURRENCE_HISTORY]:
            if other == path:
                continue
            try:
                candidate, observed_at, other_encounter = _episode_recurrence(other)
            except (OSError, KeyError, TypeError, ValueError):
                continue
            if (
                candidate == signature
                and abs(observed_at - recorded_at) <= _REPEAT_WINDOW_SECONDS
                and other_encounter not in counted
            ):
                matches.append(other)
                if other_encounter:
                    counted.add(other_encounter)
        return matches

    def _select_episode(self, path: Path, episode: dict) -> tuple[str | None, list[Path]]:
        if not self.recurring_only:
            return None, []
        if _episode_recurrence(path)[0] is None:
            return "recorded", []
        if episode["kind"] == "trial_failed":
            return None, []
        matches = self._comparisons(path)
        return (None if matches else "awaiting_recurrence"), matches

    @staticmethod
    def _comparison_evidence(paths: list[Path]) -> list[dict]:
        rows = []
        for path in paths[:3]:
            try:
                episode = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            comparison = {"episode": path.name, "kind": episode.get("kind")}
            if encounter := episode.get("encounter"):
                comparison["encounter"] = encounter
            if attempt := episode.get("failed_attempt"):
                comparison["failed_attempt"] = {
                    key: attempt[key] for key in ("action", "status", "result") if key in attempt
                }
            rows.append(comparison)
        return rows

    def _quest_item_context(self, episode: dict) -> list[dict]:
        snapshot = episode.get("observations") or {}
        attempts = episode.get("attempts", [])[-4:]
        attempted = {
            str(value).casefold()
            for attempt in attempts
            for value in attempt.get("args", {}).values()
            if value
        }
        pending = sorted(
            pending_quest_items(snapshot),
            key=lambda pair: str(pair[1].get("item_name") or "").casefold() not in attempted,
        )
        confirmed = self.memory.quest_item_sources(snapshot) if self.memory else []
        rows = []
        for quest, objective in pending[:3]:
            details = (quest.get("details") or quest.get("text") or "")[:500]
            objective_text = (quest.get("objective_text") or "")[:200]
            item = objective["required_item_id"]
            sightings = {}
            if self.memory and details:
                _, matches = self.memory.search(
                    "world",
                    details,
                    automatic=True,
                    limit=12,
                    kinds=("hazard", "creature", "gameobject", "npc", "legacy_sighting"),
                )
                for match in matches:
                    data = match["data"]
                    sightings.setdefault(
                        match["name"],
                        {
                            "name": match["name"],
                            "kind": match["kind"],
                            **{
                                key: data[key]
                                for key in ("zone", "subzone", "level")
                                if data.get(key)
                            },
                        },
                    )
            rows.append(
                {
                    "quest": quest.get("title"),
                    "objective_text": objective_text,
                    "quest_details": details,
                    "required_item": objective.get("item_name") or item,
                    "matches_recent_attempts": str(objective.get("item_name") or item).casefold()
                    in attempted,
                    "carried": objective.get("inventory_count", 0),
                    "required_count": objective["required_item_count"],
                    "past_sightings": list(sightings.values())[:5],
                    "confirmed_loot_sources": [fact for fact in confirmed if fact["item"] == item],
                }
            )
        return rows

    def _report_activity(self, episode: str, stage: str) -> None:
        path = self.outputs.parent / "learning-activity.json"
        temporary = path.with_suffix(".tmp")
        with suppress(OSError):
            temporary.write_text(json.dumps({"episode": episode, "stage": stage}) + "\n")
            temporary.replace(path)

    async def _process(self, path: Path, prior_record: dict | None = None) -> None:
        record = {"episode": path.name}
        prior_record = prior_record or {}
        if loop := prior_record.get("failure_loop"):
            record["failure_loop"] = loop
        occurrences = prior_record.get("coalesced_episodes", [])
        if occurrences:
            record["coalesced_episodes"] = occurrences
        rejected_drafts = []
        try:
            episode = json.loads(path.read_text())
            prior = await asyncio.to_thread(self.library.trial_for_episode, path.name)
            skip, comparisons = await asyncio.to_thread(self._select_episode, path, episode)
            previous = None
            if self.recurring_only and episode.get("kind") == "trial_failed" and not skip:
                previous = await asyncio.to_thread(self._previous_revision, episode)
                if "previous_authored_revision" not in previous:
                    skip = "recorded"
            if prior is not None:
                record.update(status="published", skill=prior.name, revision=prior.revision)
            elif skip:
                record.update(status=skip)
            else:
                self._report_activity(path.name, "reflecting")
                evidence = _evidence(episode, include_quest_state=self.recurring_only)
                if self.recurring_only and episode.get("kind") == "death":
                    evidence["death_attribution"] = (
                        "Review the approach, initial contact, later attackers, escape and "
                        "observed outcome. The current or last skill was present in the timeline. "
                        "Its timing alone does not establish the cause."
                    )
                if comparisons:
                    evidence["same_failure_occurrences"] = len(comparisons) + 1
                    evidence["comparable_episodes"] = await asyncio.to_thread(
                        self._comparison_evidence, comparisons
                    )
                elif occurrences:
                    evidence["same_failure_occurrences"] = len(occurrences) + 1
                if episode.get("kind") in {"action_cycle", "no_verified_progress"} and (
                    objectives := await asyncio.to_thread(self._quest_item_context, episode)
                ):
                    evidence["quest_item_objectives"] = objectives
                related = await asyncio.to_thread(self._related_episodes, path, episode)
                if related:
                    evidence["related_episodes"] = related
                if previous is None:
                    previous = await asyncio.to_thread(self._previous_revision, episode)
                reflection_evidence = {
                    **evidence,
                    **(
                        {"starter_revision": previous["starter_revision"]}
                        if "starter_revision" in previous
                        else {}
                    ),
                    **(
                        {
                            "previous_authored_revision": {
                                "revision": previous["previous_authored_revision"]["revision"],
                                "definition": {
                                    key: previous["previous_authored_revision"]["definition"][key]
                                    for key in ("name", "description", "input_schema")
                                },
                            },
                            "authored_dependencies": [
                                {
                                    "revision": row["revision"],
                                    "definition": {
                                        "name": row["definition"]["name"],
                                        "description": row["definition"]["description"],
                                    },
                                }
                                for row in previous.get("authored_dependencies", [])
                            ],
                        }
                        if "previous_authored_revision" in previous
                        else {}
                    ),
                }
                cards = await asyncio.to_thread(self._candidate_children, episode, previous)
                reflection = prior_record.get("reflection") or await _reflect(
                    self.reflector,
                    episode["goal"],
                    reflection_evidence,
                    cards,
                    allow_feature=self.propose_feature is not None,
                )
                if self.propose_feature and reflection.get("feature"):
                    record["feature_trial"] = self.propose_feature(reflection["feature"], path.name)
                record.update(reflection=reflection, status="reflected")
                if reflection["author_skill"]:
                    self._report_activity(path.name, "authoring")
                    proposal, candidate, sandbox = await self._draft(
                        path,
                        {"episode": {**evidence, **previous}, "reflection": reflection},
                        episode,
                        cards,
                        rejected_drafts,
                    )
                    record.update(
                        entry_skill=proposal["entry_skill"],
                        edits=proposal["edits"],
                        commit=candidate.commit,
                        sandbox=sandbox,
                    )
                    self._report_activity(path.name, "publishing")
                    ref = await asyncio.to_thread(
                        self.library.publish_workspace,
                        candidate.programs,
                        candidate.entry,
                        episode=path.name,
                    )
                    status = await asyncio.to_thread(self.library.trial_status, ref)
                    record.update(
                        status="published" if status == "pending" else "already_saved",
                        skill=ref.name,
                        revision=ref.revision,
                    )
        except AdmissionQueueFull as exc:
            retries = min(prior_record.get("admission_retries", 0) + 1, 5)
            record.update(
                status="waiting_for_admission",
                error=str(exc),
                admission_retries=retries,
                retry_at=time.time() + min(2**retries, 30),
            )
        except (InferenceError, OSError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            record.update(status="failed", error=str(exc))
            _LOG.warning("Learning failed for %s: %s", path.name, exc)
        if rejected_drafts:
            record["rejected_drafts"] = rejected_drafts
        target = self.outputs / path.name
        if "failure_loop" in record:
            record["processed_at"] = time.time()
        _write_learning_record(target, record)
        for duplicate in occurrences:
            self._mark_coalesced(self.episodes / duplicate, path.name)
        self._report_activity("", "")
        if record.get("reflection"):
            self.latest_reflection = {"episode": path.name, **record["reflection"]}
