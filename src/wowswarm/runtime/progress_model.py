"""Bounded estimates of verified work from a character's dispatched actions."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from wowswarm.reference.matching import numeric_reference

from .tactic_learning import attributed_choices, similarity

if TYPE_CHECKING:
    from .encounters import EncounterContext

_HISTORY = 512
_COMBAT_HISTORY = 512
_PRIOR_WEIGHT = 2
_PRIOR_PROGRESS = 0.25
_PRIOR_SECONDS = 30
_MAX_SECONDS = 600


def _probability_and_time(samples):
    opportunities = 0
    progress_weight = success_weight = time_weight = seconds_sum = 0.0
    for progress, seconds, similarity_weight, evidence_weight in samples:
        opportunities += 1
        if seconds is not None:
            time_weight += similarity_weight
            seconds_sum += similarity_weight * seconds
        if progress is not None:
            weight = similarity_weight * evidence_weight
            progress_weight += weight
            success_weight += weight * progress
    n = progress_weight + _PRIOR_WEIGHT
    progress = (success_weight + _PRIOR_WEIGHT * _PRIOR_PROGRESS) / n
    seconds = (seconds_sum + _PRIOR_WEIGHT * _PRIOR_SECONDS) / (time_weight + _PRIOR_WEIGHT)
    return {
        "progress": progress,
        "seconds": seconds,
        "support": progress_weight,
        "success_weight": success_weight,
        "progress_weight": progress_weight,
        "time_weight": time_weight,
        "opportunities": opportunities,
        "uncertainty": math.sqrt(progress * (1 - progress) / (n + 1)),
    }


def _text(value):
    return str(value).strip().casefold()[:120] if isinstance(value, (str, int)) else ""


def _proof_spec(intention):
    proof = intention["progress"]
    if "event" in proof:
        return {"event": proof["event"], "match": proof["match"]}
    return {"path": proof["path"], "op": proof["op"]}


def _item_id(snapshot, proof):
    path = proof.get("path", ())
    if len(path) == 2 and path[0] == "inventory" and proof["op"] == "increase":
        if (entry := numeric_reference(path[1])) is not None:
            return entry
        ids = {
            row["entry"]
            for row in snapshot.get("inventory", ())
            if row.get("entry") and _text(row.get("name")) == _text(path[1])
        }
        return ids.pop() if len(ids) == 1 else None
    if proof.get("event") in {"item_received", "quest_item"}:
        return numeric_reference(proof["match"].get("item"))
    return None


def _item_milestone(proof):
    return proof.get("event") in {"item_received", "quest_item"} or (
        proof.get("path", [None])[0] == "inventory" and proof["op"] == "increase"
    )


def _item_eligibility(snapshot, proof, entry):
    if entry is None:
        return False
    related = []
    quest_log = snapshot.get("quest_log", {})
    for quest, info in snapshot.get("quests", {}).items():
        for objective in info.get("objectives") or ():
            if objective and objective.get("required_item_id") == entry:
                current = quest_log.get(quest, quest_log.get(str(quest)))
                related.append(
                    current is not None
                    and not current.get("complete")
                    and objective.get("inventory_count", 0)
                    < objective.get("required_item_count", 0)
                )
    if related:
        return any(related)
    return proof.get("event") != "quest_item"


def _target_rows(snapshot, selector):
    if selector:
        yield from (
            row
            for row in snapshot.get("nearby", ())
            if selector in (_text(row.get("guid")), _text(row.get("name")))
        )


def _loot_target(row):
    if row.get("type") == "gameobject":
        return row.get("gameobject_type") == 3 and not row.get("gathering_requirements")
    return row.get("alive") is False and row.get("lootable") is True


def _guid(value):
    if isinstance(value, str) and value[:2].lower() == "0x":
        try:
            return int(value, 16)
        except ValueError:
            return None
    return numeric_reference(value)


def _observed_item_absent(before, after, args, entry, events):
    """Accept a server window for the observed source, with the item visibly absent."""
    if not (before.get("storage_capacity", {}).get("empty_bag_slots", 0) > 0):
        return False
    target = _text(args.get("target"))
    targets = {
        _guid(row["guid"])
        for row in _target_rows(before, target)
        if row.get("guid") and _loot_target(row)
    }
    windows = []
    for event in events:
        if (
            event.get("journal_id") != before["journal_id"]
            or not before["event_sequence"] < event.get("sequence", -1) <= after["event_sequence"]
        ):
            continue
        if event.get("kind") == "action_failed" and event.get("action") in {
            "inventory",
            "loot_item",
        }:
            return False
        if (
            event.get("kind") == "loot_opened"
            and event.get("event_source") == "SMSG_LOOT_RESPONSE"
            and (guid := _guid(event.get("guid"))) is not None
            and guid in targets
            and isinstance(event.get("items"), (list, tuple))
        ):
            windows.append(event["items"])
    # A pickup failure and a source without the item are distinct observations.
    return bool(windows) and all(row.get("item") != entry for items in windows for row in items)


@dataclass(frozen=True, slots=True)
class _WorkContext:
    owner: str
    action: str
    milestone: str
    target_type: str
    target: str
    distance: float | None
    in_combat: bool
    item: int | None
    item_eligible: bool


def _work_context(snapshot, intention, action, args):
    proof = _proof_spec(intention)
    if "event" in proof:
        milestone = proof["event"]
    else:
        # Retain the observation and operation without binding to a quest, item, or creature.
        root, *path = proof["path"]
        if root in {"inventory", "quest_log", "nearby", "recipes", "equipment", "spellbook"}:
            path = path[1:]
        milestone = "/".join((root, *(part for part in path if not part.isdecimal()), proof["op"]))
    selector = _text(args.get("target"))
    candidates = _target_rows(snapshot, selector)
    if action == "loot":
        candidates = (row for row in candidates if _loot_target(row))
    target = min(candidates, key=lambda row: row.get("distance", math.inf), default=None)
    if target is None:
        key = "/".join(
            filter(
                None,
                (
                    selector,
                    _text(args.get("destination")),
                    _text(args.get("heading")),
                    _text(args.get("item")),
                ),
            )
        )
        target_type = "unseen" if selector else "other"
        distance = args.get("yards") if action in {"scout", "follow_road"} else None
    else:
        target_type = target.get("type", "unit")
        key = _text(target.get("name")) or selector
        distance = target.get("distance")
    item = _item_id(snapshot, proof) if action == "loot" else None
    return _WorkContext(
        snapshot["character"]["guid"],
        action,
        milestone,
        target_type,
        key,
        distance,
        bool(snapshot["character"].get("in_combat")),
        item,
        _item_eligibility(snapshot, proof, item) if action == "loot" else False,
    )


def _work_similarity(sample, query):
    if (sample.owner, sample.action, sample.milestone) != (
        query.owner,
        query.action,
        query.milestone,
    ):
        return 0.0
    if (sample.distance is None) != (query.distance is None):
        distance = 0.5
    elif sample.distance is None:
        distance = 0.0
    else:
        distance = abs(math.log1p(sample.distance) - math.log1p(query.distance))
    cost = (
        distance
        + 1.25 * (sample.target != query.target)
        + 0.65 * (sample.target_type != query.target_type)
        + 1.25 * (sample.in_combat != query.in_combat)
    )
    return math.exp(-cost)


def _search_evidence(before, after):
    start, end = before["character"], after["character"]
    a, b = start.get("position"), end.get("position")
    if not (a and b) or start.get("map_id") != end.get("map_id"):
        return 0.0
    yards = math.dist((a["x"], a["y"]), (b["x"], b["y"]))
    return min(0.5, yards / 100)


@dataclass(frozen=True, slots=True)
class _WorkSample:
    id: str
    context: _WorkContext
    progress: bool | None
    seconds: float
    weight: float


class ProgressModel:
    """Per-character progress probabilities and elapsed time from observed outcomes.

    Planner samples are stored privately under the character directory. The
    encounter learner can replay its own completed records via ``update``.
    """

    def __init__(self, directory: Path | None = None):
        self.path = Path(directory) / "progress.sqlite" if directory is not None else None
        self.work = deque(maxlen=_HISTORY)
        self.combat = OrderedDict()
        if self.path is not None and self.path.is_file():
            with self._connect() as db:
                rows = db.execute(
                    "SELECT id, context, progress, seconds, weight FROM attempts "
                    "ORDER BY rowid DESC LIMIT ?",
                    (_HISTORY,),
                ).fetchall()
            for step_id, context, progress, seconds, weight in reversed(rows):
                self.work.append(
                    _WorkSample(
                        step_id,
                        _WorkContext(**json.loads(context)),
                        None if progress is None else bool(progress),
                        seconds,
                        weight,
                    )
                )

    def _connect(self):
        return closing(sqlite3.connect(self.path))

    def record_attempt(
        self,
        step_id,
        action,
        args,
        *,
        before,
        after,
        intention_before,
        intention_after,
        seconds,
        loot_events: Iterable[Mapping] = (),
        outcome_known=True,
    ) -> bool:
        """Record one executed pursuit using the planner's verified Intention views."""
        if (
            not intention_before
            or not intention_after
            or intention_before["status"] != "ready"
            or intention_before["objective"] != intention_after["objective"]
            or before["character"]["guid"] != after["character"]["guid"]
            or before["journal_id"] != after["journal_id"]
            or not math.isfinite(seconds)
            or seconds < 0
        ):
            return False
        spec = _proof_spec(intention_before)
        if spec != _proof_spec(intention_after):
            return False
        old, new = intention_before["progress"], intention_after["progress"]
        context = _work_context(before, intention_before, action, args)
        receipt = new.get("last_verified", {})
        progress, weight = None, 0.0
        if (
            new["verified_count"] > old["verified_count"]
            and receipt.get("journal_id") == before["journal_id"]
            and before["event_sequence"] < receipt["sequence"] <= after["event_sequence"]
        ):
            progress, weight = True, 1.0
        elif (
            outcome_known
            and new["verified_count"] == old["verified_count"]
            and intention_after["unproven_attempts"] > intention_before["unproven_attempts"]
            and intention_after["evidence"]
            == {"journal_id": after["journal_id"], "sequence": after["event_sequence"]}
            and (
                intention_after["status"] == "ready"
                or intention_after.get("reason") == "attempts_without_verified_progress"
            )
        ):
            weight = 1.0
            if _item_milestone(spec) and action in {"loot", "fight", "engage"}:
                weight = float(
                    action == "loot"
                    and context.item_eligible
                    and _observed_item_absent(before, after, args, context.item, loot_events)
                )
            elif action in {"scout", "search"}:
                weight = _search_evidence(before, after)
            if weight:
                progress = False
        sample = _WorkSample(step_id, context, progress, min(seconds, _MAX_SECONDS), weight)
        if self.path is None:
            if any(row.id == step_id and row.context.owner == context.owner for row in self.work):
                return False
        elif not self._write(sample):
            return False
        self.work.append(sample)
        return True

    def _write(self, sample):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempts (owner TEXT, id TEXT, context TEXT, "
                "progress INTEGER, seconds REAL, weight REAL, PRIMARY KEY (owner, id))"
            )
            insert = db.execute(
                "INSERT OR IGNORE INTO attempts VALUES (?, ?, ?, ?, ?, ?)",
                (
                    sample.context.owner,
                    sample.id,
                    json.dumps(asdict(sample.context)),
                    sample.progress,
                    sample.seconds,
                    sample.weight,
                ),
            )
            if not insert.rowcount:
                return False
            db.execute(
                "DELETE FROM attempts WHERE rowid <= COALESCE((SELECT rowid FROM attempts "
                "ORDER BY rowid DESC LIMIT 1 OFFSET ?), 0)",
                (_HISTORY,),
            )
        return True

    def _work_samples(self, query):
        for sample in self.work:
            w = _work_similarity(sample.context, query)
            if w < 0.08:
                continue
            progress = sample.progress
            if query.action == "loot" and (
                sample.context.item != query.item
                or sample.context.item_eligible != query.item_eligible
            ):
                progress = None
            yield progress, sample.seconds, w, sample.weight

    def alternatives(self, snapshot, intention, candidates):
        """Estimate every offered alternative. The caller owns action eligibility."""
        if not intention or intention["status"] != "ready":
            return []
        rows = []
        for action, args in candidates:
            context = _work_context(snapshot, intention, action, args)
            stats = _probability_and_time(self._work_samples(context))
            supported = stats["support"] > 0
            rows.append(
                {
                    "action": action,
                    "args": dict(args),
                    "progress": round(stats["progress"], 3),
                    "seconds": round(stats["seconds"], 1),
                    "support": round(stats["support"], 3),
                    "time_support": round(stats["time_weight"], 3),
                    "seconds_to_progress": round(stats["seconds"] / stats["progress"], 1)
                    if supported
                    else None,
                    "progress_per_minute": round(60 * stats["progress"] / stats["seconds"], 3)
                    if supported
                    else None,
                }
            )
        return rows

    def shortlist(self, snapshot, intention, candidates, *, limit=3):
        """Offer only sampled alternatives, ordered by expected progress per minute."""
        # A weak similarity to a different NPC can inform a time estimate. It
        # must not put an arbitrary visible NPC ahead of the current objective.
        if not intention or intention["status"] != "ready":
            return []
        successful = {
            (
                s.context.owner,
                s.context.action,
                s.context.milestone,
                s.context.target,
                s.context.item,
                s.context.item_eligible,
            )
            for s in self.work
            if s.progress
        }
        sampled = []
        for row in self.alternatives(snapshot, intention, candidates):
            if row["support"] < 1 or row["progress_per_minute"] is None:
                continue
            q = _work_context(snapshot, intention, row["action"], row["args"])
            if (q.owner, q.action, q.milestone, q.target, q.item, q.item_eligible) in successful:
                sampled.append(row)
        sampled.sort(key=lambda row: (row["progress_per_minute"], row["support"]), reverse=True)
        return sampled[: max(0, limit)]

    def update(self, record: dict) -> None:
        """Load completed encounter evidence using the controller's existing attribution."""
        from .encounters import EncounterContext

        if not record.get("learnable", True) or record["id"] in self.combat:
            return
        self.combat[record["id"]] = tuple(
            (
                EncounterContext(**row["context"]),
                row["tactic"],
                outcome["progress"],
                min(_MAX_SECONDS, outcome["seconds"]) if outcome["progress"] is not None else None,
            )
            for row, outcome in attributed_choices(record)
        )
        if len(self.combat) > _COMBAT_HISTORY:
            self.combat.popitem(last=False)

    def estimate(self, context: EncounterContext, tactic: str) -> dict:
        samples = (
            (progress, seconds, weight, 1.0)
            for encounter in self.combat.values()
            for prior, name, progress, seconds in encounter
            if name == tactic and (weight := similarity(prior, context)) >= 0.1
        )
        return _probability_and_time(samples)
