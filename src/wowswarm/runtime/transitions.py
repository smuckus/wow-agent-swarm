"""Private decision and execution evidence, indexed at scheduler boundaries."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from .commitment import Commitment
from .consequences import Horizon, bearing_context, context, effects, state_key
from .objective_outcomes import ObjectiveReceipts, quest_trials
from .prediction import (
    PRIVATE_LIMIT,
    VERSION,
    WINDOWS,
    Example,
    OutcomeModel,
    binding_key,
    censored,
    features,
    fraction,
    position,
    power,
    proposed_feature,
    target_unit,
)
from .skill_effects import EVENTS, STARTER_EFFECTS, measure
from .training_history import SWEEP_INTERVAL, TrainingHistory

_LOG = logging.getLogger(__name__)
_CREDIT = {
    "quest_kill",
    "quest_complete",
    "quest_item",
    "quest_rewarded",
    "quest_accepted",
    "crafted",
    "item_equipped",
    "items_repaired",
    "spell_learned",
    "item_bought",
    "item_sold",
}
_EVENTS = _CREDIT | {
    "action_failed",
    "xp_gained",
    "item_received",
    "area_discovered",
    "home_bound",
    "trade_completed",
    "attack_started",
    "resurrected",
    "disconnected",
}
CLEAR_SECONDS = 4
MAX_FOLLOW_UP = 180


def _encode(data):
    return json.dumps(data, default=str, separators=(",", ":"), allow_nan=False)


def _view(snapshot):
    # Keep the observed facts behind the features. The full private client journal
    # is addressable by journal id and sequence range.
    return {
        k: snapshot[k]
        for k in (
            "journal_id",
            "event_sequence",
            "state_version",
            "breath",
            "environmental_damage",
            "character",
            "armor_class",
            "equipment",
            "inventory",
            "storage_capacity",
            "quest_log",
        )
        if k in snapshot
    } | {
        "nearby": [
            {
                k: u[k]
                for k in (
                    "guid",
                    "name",
                    "type",
                    "level",
                    "distance",
                    "health",
                    "max_health",
                    "alive",
                    "position",
                    "target",
                    "in_combat",
                    "static_faction_reaction",
                )
                if k in u
            }
            for u in snapshot.get("nearby", ())[:64]
        ]
    }


def _delta(before, after, key):
    if before.get(key) is not None and after.get(key) is not None:
        return after[key] - before[key]
    return None


def outcomes(before, after, events, kind, seconds, *, target=None, result=None):
    a, b = before["character"], after["character"]

    def items(s):
        return sum(i.get("count", 1) for i in s.get("inventory", ()))

    def gear(s):
        return [i and i.get("entry") for i in s.get("equipment", ())]

    def attacked(s):
        return {
            u["guid"]
            for u in s.get("nearby", ())
            if u.get("alive")
            and u.get("target") == a["guid"]
            and (u.get("in_combat") or s["character"].get("in_combat"))
        }

    incoming = {
        e["attacker"]
        for e in events
        if e["kind"] == "attack_started" and e.get("target") == a["guid"] and e.get("attacker")
    }
    contact = ((incoming | attacked(after)) - attacked(before)) or (
        not a.get("in_combat") and b.get("in_combat")
    )
    interrupted = (
        kind in {"action_interrupted", "skill_interrupted", "skill_timed_out"}
        or result == "interrupted"
    )
    lived = a["alive"] or any(e["kind"] == "resurrected" for e in events)
    labels = dict(
        **effects(before, after, events),
        death=int(not b["alive"]) if lived else None,
        recovery=int(b["alive"]) if not a["alive"] else None,
        contact=int(bool(contact)),
        cleared=int(b["alive"] and not b.get("in_combat")) if a.get("in_combat") else None,
        completed=None
        if interrupted
        else int(kind in ("skill_completed", "action_returned") and result != "failed"),
        interrupted=int(interrupted),
        credit=int(any(e["kind"] in _CREDIT for e in events)),
        xp=sum(e.get("total_exp") or 0 for e in events if e["kind"] == "xp_gained"),
        discovery=int(any(e["kind"] == "area_discovered" for e in events)),
        health=fraction(b, "health"),
        power=fraction(b, power(b)),
        health_delta=_delta(a, b, "health"),
        power_delta=_delta(a, b, power(a)) if power(a) == power(b) else None,
        level=_delta(a, b, "level"),
        money=_delta(a, b, "money"),
        displacement=math.dist(position(a), position(b))
        if position(a) and position(b) and a.get("map_id") == b.get("map_id")
        else None,
        seconds=seconds,
        inventory=items(after) - items(before),
        equipment=int(gear(after) != gear(before)),
        found=int(target_unit(after, target) is not None)
        if target and not target_unit(before, target)
        else None,
        arrived=int(result == "arrived")
        if result in ("arrived", "blocked", "partial", "interrupted", "unreachable")
        else None,
    )
    return {k: round(v, 4) for k, v in labels.items() if v is not None}


def examples(db, limit=4096):
    rows = db.execute(
        """SELECT action,inputs,labels,revision,location,followup,
        json_extract(details,'$.contact_point'),json_extract(details,'$.encounter'),
        json_extract(details,'$.objective_trials'),args FROM transitions
        WHERE labels IS NOT NULL AND version=? ORDER BY id DESC LIMIT ?""",
        (VERSION, limit),
    ).fetchall()
    for action, x, y, revision, loc, later, contact, joined, trials, args in reversed(rows):
        if trials:
            for trial in json.loads(trials):
                yield Example.from_record(trial)
        inputs, labels = json.loads(x), json.loads(y)
        if joined:
            data = json.loads(joined)
            inputs, labels = data["inputs"], data["outcomes"]
        yield Example(
            action,
            {k: v for k, v in inputs.items() if k not in ("recent_progress", "failures")},
            {k: v for k, v in labels.items() if k != "proof"} | json.loads(later or "{}"),
            revision,
            tuple(json.loads(loc)),
            tuple(json.loads(contact)) if contact else (),
            binding=binding_key(json.loads(args)) if action.startswith("skill:") else "",
        )


@dataclass
class UnfinishedFight:
    row: int
    stamp: float
    guid: str
    journal: str
    original: tuple
    receipts: list

    def matches(self, snapshot, target, revision):
        unit = target_unit(snapshot, target)
        return (
            unit
            and unit["guid"] == self.guid
            and unit.get("alive")
            and snapshot["character"].get("in_combat")
            and snapshot["journal_id"] == self.journal
            and time.monotonic() - self.stamp < 3
            and self.original[4] == revision
        )


class Transitions:
    """One writer per agent, no fleet training, including normalization statistics."""

    def __init__(self, path, player, owner, *, foundation=(), bounded=False):
        self.player = player
        self.owner = owner
        self.model = OutcomeModel(foundation)
        self.objectives = ObjectiveReceipts()
        if path != ":memory:" and not Path(path).exists() and Path(f"{path}.zst").exists():
            raise FileExistsError(f"Restore archived history {path}.zst before resuming")
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS quest_effort(quest INTEGER PRIMARY KEY, seconds REAL);
            CREATE TABLE IF NOT EXISTS identity(singleton INTEGER PRIMARY KEY, guid TEXT);
            CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, stamp REAL, scope TEXT,
                reference TEXT, chosen TEXT, details TEXT, dispatched INTEGER);
            CREATE TABLE IF NOT EXISTS experiments(version INTEGER,proposal TEXT,episode TEXT,
                n INTEGER DEFAULT 0, baseline_loss REAL DEFAULT 0, trial_loss REAL DEFAULT 0,
                PRIMARY KEY(version,proposal));
            CREATE TABLE IF NOT EXISTS commitments(opening INTEGER PRIMARY KEY, sample TEXT);
            CREATE TABLE IF NOT EXISTS loadouts(id INTEGER PRIMARY KEY, contents TEXT);
        """)
        self.db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (owner,))
        if self.db.execute("SELECT guid FROM identity").fetchone()[0] != owner:
            self.db.close()
            raise ValueError("Experience belongs to another character")
        # Keep old rows in place. The public SQL view restores both snapshots for
        # offline replay, including readers that open SQLite without this class.
        if self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transitions'"
        ).fetchone():
            self.db.executescript("""
                BEGIN IMMEDIATE;
                ALTER TABLE transitions RENAME TO transition_records;
                ALTER TABLE transition_records ADD COLUMN before_loadout INTEGER;
                ALTER TABLE transition_records ADD COLUMN after_loadout INTEGER;
                COMMIT;
            """)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS transition_records(id INTEGER PRIMARY KEY, stamp REAL,
                version INTEGER, token TEXT, parent TEXT, decision INTEGER, action TEXT,
                revision TEXT, args TEXT, inputs TEXT, location TEXT,
                before TEXT, status TEXT, details TEXT, labels TEXT, followup TEXT,
                before_loadout INTEGER, after_loadout INTEGER);
            CREATE INDEX IF NOT EXISTS recent_fights ON transition_records(id)
                WHERE action='skill:fight' AND status='skill_completed';
            CREATE VIEW IF NOT EXISTS transitions AS
                SELECT r.id, stamp, version, token, parent, decision, action, revision,
                       args, inputs, location,
                       CASE WHEN before_loadout IS NULL THEN r.before
                            ELSE json_patch(r.before, b.contents) END AS before,
                       status,
                       CASE WHEN after_loadout IS NULL THEN r.details
                            ELSE json_patch(r.details, json_object('after',json(a.contents)))
                       END AS details, labels, followup
                FROM transition_records r
                LEFT JOIN loadouts b ON b.id=r.before_loadout
                LEFT JOIN loadouts a ON a.id=r.after_loadout;
        """)
        self._last_loadout = (None, None)
        self.db.execute("UPDATE transition_records SET status='unknown' WHERE status IS NULL")
        self.trials = {}
        for (proposal,) in self.db.execute(
            "SELECT proposal FROM experiments WHERE version=? AND n<100 LIMIT 3",
            (VERSION,),
        ):
            # Old trials for planner-written proof have no new labels.
            with suppress(ValueError):
                self.trials[proposal] = proposed_feature(json.loads(proposal))
        self.model.quest_seconds.update(self.db.execute("SELECT * FROM quest_effort"))
        self.quest_intent = None
        self.quest_work = {}
        self.open = {}
        self.pending = {}
        self.horizons = {}
        self.unfinished_fight = None
        self.continuations = {}
        self.commitment = None
        self.training = None
        self._until_sweep = SWEEP_INTERVAL
        self.retired_choices = (0, 0)
        self.total = self.db.execute(
            "SELECT count(*) FROM transition_records WHERE labels IS NOT NULL"
        ).fetchone()[0]
        if (
            bounded
            or self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_totals'"
            ).fetchone()
        ):
            self.training = TrainingHistory(self.db, self.model, examples(self.db))
            self.total += self.db.execute("SELECT examples FROM history_totals").fetchone()[0]
            self.db.execute("BEGIN IMMEDIATE")
            with self.db:
                self.training.sweep(())
            self.retired_choices = self.db.execute(
                "SELECT choices,changed FROM history_totals"
            ).fetchone()
        else:
            for row in examples(self.db):
                self.model.learn(row)
        for (payload,) in reversed(
            self.db.execute(
                "SELECT sample FROM commitments ORDER BY opening DESC LIMIT ?", (PRIVATE_LIMIT,)
            ).fetchall()
        ):
            self.model.learn(Example.from_record(json.loads(payload)))
        self.staged = None

    def _record_view(self, snapshot):
        view = _view(snapshot)
        # Lists are atomic in JSON Merge Patch, including nulls inside item fields.
        items = {
            k: view.pop(k)
            for k in ("inventory", "equipment")
            if isinstance(view.get(k), (list, tuple))
        }
        if not items:
            return view, None
        contents = _encode(items)
        if contents != self._last_loadout[0]:
            key = self.db.execute(
                "INSERT INTO loadouts(contents) VALUES (?)", (contents,)
            ).lastrowid
            self._last_loadout = (contents, key)
        return view, self._last_loadout[1]

    def propose(self, spec, episode):
        """Start a shadow comparison against future examples only."""
        feature = proposed_feature(spec)
        if len(self.trials) >= 3:
            return "trial_limit"
        key = json.dumps(spec, sort_keys=True)
        added = self.db.execute(
            "INSERT OR IGNORE INTO experiments(version,proposal,episode) VALUES(?,?,?)",
            (VERSION, key, episode),
        )
        if not added.rowcount:
            return "already_proposed"
        self.trials[key] = feature
        return "shadow"

    def _forecasts(self, action, inputs, revision, loc):
        forecasts = {}
        if not self.trials or not action.startswith("skill:") and action != "action:move_to":
            return forecasts
        baseline = self.model.predict(action, inputs, revision, loc)
        for name, feature in self.trials.items():
            key = json.loads(name)["predict"]
            if feature.apply(inputs) is not None and baseline.support.get(key, 0) > 0.5:
                alt = self.model.predict(action, inputs, revision, loc, trial=feature)
                forecasts[name] = (key, baseline.adjusted(key, 0.5), alt.adjusted(key, 0.5))
        return forecasts

    def _score_trials(self, forecasts, labels):
        for spec, (k, a, b) in forecasts.items():
            if k not in labels or spec not in self.trials:
                continue
            row = self.db.execute(
                """UPDATE experiments SET n=n+1,
                baseline_loss=baseline_loss+?,trial_loss=trial_loss+?
                WHERE version=? AND proposal=? RETURNING n""",
                ((labels[k] - a) ** 2, (labels[k] - b) ** 2, VERSION, spec),
            ).fetchone()
            if row[0] >= 100:
                del self.trials[spec]

    def repeats(self, snapshot):
        """Same request, same starting state, no net gain. Include A/B/A cycles."""
        rows = self.db.execute(
            """SELECT action, revision, args, before, labels FROM transitions
               WHERE parent IS NULL AND action LIKE 'skill:%'
               ORDER BY id DESC LIMIT 12"""
        )
        return self.repeat_counts(snapshot, rows)

    @staticmethod
    def repeat_counts(snapshot, rows):
        matches = Counter()
        current = state_key(snapshot)
        here = position(snapshot["character"])
        for action, revision, args, before, labels in rows:
            if not labels:
                break
            y = json.loads(labels)
            if any(
                y.get(k)
                for k in (
                    "work",
                    "recovery",
                    "money",
                    "xp",
                    "durability_gain",
                    "found",
                    "discovery",
                )
            ):
                break
            view = json.loads(before)
            there = position(view["character"])
            if not here or not there or math.dist(here, there) > 6 or current != state_key(view):
                continue
            matches[
                action.removeprefix("skill:"),
                revision,
                json.dumps(json.loads(args), sort_keys=True),
            ] += 1
        return matches

    def plateau(self):
        """Use actual outer skills. Immediate effects alone do not establish progress."""
        attempts = Counter()
        places = set()
        failures = Counter()
        recent = set()
        rows = self.db.execute(
            """SELECT action, args, labels, json_extract(before,'$.character.position'), revision,
                      CASE WHEN status='skill_needs_replan'
                      THEN json_extract(details,'$.reason') END
               FROM transition_records
               WHERE parent IS NULL AND action LIKE 'skill:%'
               ORDER BY id DESC LIMIT 12"""
        ).fetchall()
        pairs = Counter((row[0], row[1]) for row in rows)
        for action, args, labels, location, revision, failure in rows:
            if not labels:
                break
            y = json.loads(labels)
            # Repeating the same request and returning to a prior state is
            # not progress, even when an intermediate step met its proof.
            if (
                pairs[action, args] >= 2
                and y.get("equipment")
                and not (y.get("work") or y.get("durability_gain"))
            ):
                y.pop("equipment", None)
                y.pop("credit", None)
            if any(
                y.get(k)
                for k in (
                    "work",
                    "durability_gain",
                    "credit",
                    "money",
                    "xp",
                    "inventory",
                    "equipment",
                    "discovery",
                    "found",
                    "recovery",
                )
            ):
                break
            name = action.removeprefix("skill:")
            # An intervening menu or a different argument does not make an
            # unchanged failure new. Report only recently observed failures.
            if isinstance(failure, str) and failure:
                key = (name, revision, failure)
                failures[key] += 1
                if attempts.total() < 3:
                    recent.add(key)
            attempts[name] += 1
            if loc := json.loads(location or "null"):
                places.add((round(loc["x"] / 40), round(loc["y"] / 40)))
        if attempts.total() < 10:
            return None
        blocked = [
            dict(skill=name, revision=revision, reason=reason[:120], count=n)
            for (name, revision, reason), n in failures.most_common()
            if n >= 3 and (name, revision, reason) in recent
        ]
        return {
            **({"repeated_failures": blocked} if blocked else {}),
            "attempts": attempts.total(),
            "repeated": dict(attempts.most_common(4)),
            "areas_sampled": len(places),
        }

    def uncredited_kills(self, snapshot):
        """Report repeated, identified XP kills with unchanged current counters.

        Only compare the same active quest and counter state. Late credit,
        a different objective count or an incomplete journal invalidates a match.
        """
        log = snapshot.get("quest_log", {})
        if not log:
            return {}
        counts = {q: Counter() for q in log}
        seen = set()
        for args, before, details in self.db.execute(
            """SELECT args, before, details FROM transition_records
               WHERE action='skill:fight' AND status='skill_completed'
               ORDER BY id DESC LIMIT 24"""
        ):
            start, end = json.loads(before), json.loads(details)
            target = json.loads(args).get("target")
            if not isinstance(target, str) or not target.startswith("0x"):
                continue
            unit = target_unit(start, target)
            if not unit or not unit.get("name"):
                continue
            receipt = next(
                (
                    e
                    for e in end["events"]
                    if e["kind"] == "xp_gained"
                    and e.get("exp_type") == "kill"
                    and e.get("target") == int(unit["guid"], 16)
                ),
                None,
            )
            if not receipt:
                continue
            key = (receipt.get("journal_id"), receipt.get("sequence"))
            if None in key or key in seen:
                continue
            seen.add(key)
            for quest, state in log.items():
                old = start.get("quest_log", {}).get(str(quest))
                new = end["after"].get("quest_log", {}).get(str(quest))
                if (
                    old
                    and new
                    and state.get("counts")
                    and not state.get("complete")
                    and old.get("counts") == new.get("counts") == state["counts"]
                ):
                    counts[quest][unit["name"]] += 1
        return {
            q: dict((name, n) for name, n in c.most_common(3) if n >= 2) for q, c in counts.items()
        }

    def _events(self, snapshot, contract):
        events = self.player.events(
            _EVENTS | EVENTS if contract else _EVENTS, after=snapshot["event_sequence"]
        )
        # Receipts are replay inputs. Keep identities and confirmation fields
        # without copying entire quest texts or vendor catalogs on every action.
        compact = []
        for event in events:
            if event["kind"] in (
                "vendor_stock",
                "trainer_offers",
                "quest_info",
                "dialog",
                "loot_opened",
            ):
                row = {
                    k: event[k]
                    for k in (
                        "kind",
                        "sequence",
                        "journal_id",
                        "event_source",
                        "guid",
                        "quest_id",
                        "trainer",
                        "vendor",
                    )
                    if k in event
                }
                if event["kind"] == "loot_opened" and "items" in event:
                    row["items"] = [{"item": i["item"]} for i in event["items"]]
                if event["kind"] == "dialog":
                    row["dialog"] = {"guid": event["dialog"].get("guid")}
                compact.append(row)
            else:
                compact.append(event)
        return compact

    def start(self, token, parent, action, revision, args, snapshot, *, contract=None):
        if not snapshot.get("character") or snapshot["character"]["guid"] != self.owner:
            return
        if contract is None:
            contract = (
                STARTER_EFFECTS.get(action.removeprefix("skill:"), ())
                if action.startswith("skill:")
                else ()
            )
        if self.commitment and action.startswith("skill:"):
            self._observe_combat(snapshot)
            if self.commitment and action == "skill:retreat":
                self.commitment.withdrew = True
        decision = None
        target = args.get("target")
        continuation = None
        if self.unfinished_fight and action.startswith("skill:"):
            if action == "skill:fight" and self.unfinished_fight.matches(
                snapshot, target, revision
            ):
                continuation = self.unfinished_fight
            else:
                self.horizons.pop(self.unfinished_fight.row, None)
            self.unfinished_fight = None
        if action == "action:move_to" and parent in self.open:
            # The destination is tactical. Sightings belong to the actual search target.
            origin = self.open[parent]
            if origin[3] in {"skill:explore_for", "skill:search_nearby"}:
                target = origin[-1]
        loc = ()
        route = None
        if action == "action:move_to" and (p := position(snapshot["character"])):
            dest = tuple(args.get("positional", ())[:3])
            if len(dest) == 3 and all(isinstance(n, (float, int)) for n in dest):
                route = (p, dest)
                loc = (snapshot["character"]["map_id"], *dest)
        if action == "action:reclaim_corpse" and (point := position(snapshot["character"])):
            loc = (snapshot["character"]["map_id"], *point)
        inputs = None
        if self.staged and self.staged[0] == action:
            _, expected, values, decision, stamp = self.staged
            self.staged = None
            if time.monotonic() - stamp < 3 and (expected in (loc, target)):
                inputs = values
            else:
                decision = None
        if inputs is None:
            inputs = features(snapshot, target=target, route=route)
        inputs = inputs | context(snapshot, action, args)
        if action == "skill:move_by_bearing":
            bearing, loc = bearing_context(snapshot, args, self.model)
            inputs.update(bearing)
        view, loadout = self._record_view(snapshot)
        row = self.db.execute(
            """INSERT INTO transition_records
            (stamp,version,token,parent,decision,action,revision,args,inputs,location,before,before_loadout)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                time.time(),
                VERSION,
                token,
                parent,
                decision,
                action,
                revision,
                _encode(args),
                _encode(inputs),
                _encode(loc),
                _encode(view),
                loadout,
            ),
        ).lastrowid
        if decision:
            self.db.execute("UPDATE decisions SET dispatched=? WHERE id=?", (row, decision))
        if parent is None and action.startswith("skill:"):
            intent, self.quest_intent = self.quest_intent, None
            quests = (args["quest"],) if "quest" in args else ()
            if intent and intent[:2] == (action, args):
                quests = intent[2]
            self.quest_work[token] = quests
        self.open[token] = (
            row,
            time.monotonic(),
            snapshot,
            action,
            revision,
            inputs,
            loc,
            self._forecasts(action, inputs, revision, loc),
            (contract, dict(args)),
            target,
        )

        if continuation:
            self.continuations[token] = continuation
            previous = continuation.row
            # Roll the original observation clock forward rather than
            # restarting it every time the scheduler returns.
            if previous in self.horizons:
                self.horizons[row] = self.horizons.pop(previous)
            self.db.execute(
                "UPDATE transition_records SET followup="
                "(SELECT followup FROM transition_records WHERE id=?) "
                "WHERE id=?",
                (previous, row),
            )
        elif action == "action:move_to" or (parent is None and action.startswith("skill:")):
            self.horizons[row] = Horizon(
                self.open[token][1],
                snapshot["journal_id"],
                snapshot["event_sequence"],
                {
                    k: snapshot[k]
                    for k in ("character", "equipment", "storage_capacity")
                    if k in snapshot
                },
                lived=bool(snapshot["character"].get("alive")),
            )

    def end(self, token, kind, reason=None, result=None):
        if not self.training:
            return self._end(token, kind, reason, result)
        # Commit the raw result and its learning evidence together.
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            result = self._end(token, kind, reason, result)
            self._until_sweep -= 1
            if self._until_sweep <= 0:
                protected = self.pending.keys() | self.horizons.keys()
                if self.unfinished_fight:
                    protected.add(self.unfinished_fight.row)
                if self.commitment:
                    protected.add(self.commitment.row)
                self.training.sweep(protected)
                self._last_loadout = (None, None)
                self._until_sweep = SWEEP_INTERVAL
            return result

    def _end(self, token, kind, reason, result):
        item = self.open.pop(token, None)
        if not item:
            return
        row, began, before, action, revision, inputs, loc, forecasts, (contract, args), target = (
            item
        )
        after = self.player.snapshot(radius=None)
        char = after.get("character") or {}
        same = char.get("guid") == self.owner and before.get("journal_id") == after.get(
            "journal_id"
        )
        events = self._events(before, contract) if same else []
        observations = measure(contract, args, before, after, events)
        labels = None
        if same and not any(e["kind"] == "disconnected" for e in events):
            labels = outcomes(
                before,
                after,
                events,
                kind,
                time.monotonic() - began,
                target=target,
                result="interrupted" if reason == "interrupted" else result,
            )
            for observed in observations:
                if (
                    observed["status"] == "verified"
                    or observed["status"] == "unconfirmed"
                    and not labels.get("interrupted")
                ):
                    labels["effect:" + observed["kind"]] = int(observed["status"] == "verified")
            if any(r["status"] == "verified" for r in observations):
                labels["effect"] = 1
            elif (
                observations
                and all(r["status"] == "unconfirmed" for r in observations)
                and not labels.get("interrupted")
            ):
                labels["effect"] = 0
        if (
            labels
            and labels.get("interrupted")
            and not (labels.get("contact") or labels.get("death"))
            and (
                labels.get("found") or reason == "scheduler_stopped" or kind == "action_interrupted"
            )
        ):
            # Stopping on first sight, test teardown and external cancellation
            # are not failed approaches. Keep the observed partial effects.
            labels.pop("interrupted", None)
        encounter = None
        if action == "skill:fight":
            # Timed-out invocations are observable, incomplete pieces of
            # one engagement. Train once from its original opening. Never
            # join across a skill switch, opponent change or reconnect.
            previous = self.continuations.pop(token, None)
            original = previous.original if previous else item
            receipts = previous.receipts if previous else []
            receipts.extend(e for e in events if e["kind"] in _EVENTS)
            opponent = target_unit(after, target)
            if (
                labels
                and char.get("in_combat")
                and char.get("alive")
                and opponent
                and opponent.get("alive")
                and (kind == "skill_timed_out" or reason == "fight timed out")
            ):
                labels["censored"] = 1
                self.unfinished_fight = UnfinishedFight(
                    row,
                    time.monotonic(),
                    opponent["guid"],
                    after["journal_id"],
                    original,
                    receipts,
                )
            elif original is not item and labels and not censored(action, labels):
                initial = original[2]
                # Keep the final attempt's immediate receipts on its own
                # row, and use the entire exchange as the learning example.
                joined = outcomes(
                    initial,
                    after,
                    receipts,
                    kind,
                    time.monotonic() - original[1],
                    target=target,
                    result=result,
                )
                encounter = dict(first=original[0], inputs=original[5], outcomes=joined)
        if labels and censored(action, labels):
            labels["censored"] = 1
        contact_point = ()
        if (
            loc
            and labels
            and labels.get("contact")
            and labels.get("interrupted")
            and char.get("map_id") == loc[0]
        ):
            contact_point = position(char) or ()
        trials = (
            list(self.objectives.observe(action, target, before, after, events)) if labels else []
        )
        quests = self.quest_work.pop(token, None)
        if labels and quests is not None:
            trials.extend(
                quest_trials(
                    self.model,
                    self.db,
                    before,
                    after,
                    events,
                    action.removeprefix("skill:"),
                    quests,
                    labels["seconds"],
                )
            )
        for trial in trials:
            self.model.learn(trial)
            if self.training:
                self.training.remember(trial)
        view, loadout = self._record_view(after)
        self.db.execute(
            "UPDATE transition_records SET status=?,details=?,labels=?,after_loadout=? WHERE id=?",
            (
                kind if labels else "unknown",
                _encode(
                    dict(
                        reason=reason,
                        result=result,
                        events=events,
                        contract=[asdict(e) for e in contract],
                        effects=observations,
                        after=view,
                        contact_point=contact_point,
                        forecasts=forecasts,
                        **({"objective_trials": [asdict(t) for t in trials]} if trials else {}),
                        **({"encounter": encounter} if encounter else {}),
                    )
                ),
                _encode(labels) if labels else None,
                loadout,
                row,
            ),
        )
        # A skill switch censors the unfinished tactic, not the outcome
        # of initiating the exchange. Keep one opening through continuations.
        if not labels:
            self.commitment = None
        elif action.startswith("skill:"):
            if not self.commitment:
                self.commitment = Commitment.from_attempt(
                    action, labels, row, began, before, target, inputs
                )
            if self.commitment:
                self._observe_combat(after)
        if not labels or labels.get("censored"):
            if not self.unfinished_fight or self.unfinished_fight.row != row:
                self.horizons.pop(row, None)
            return observations
        if encounter:
            inputs = encounter["inputs"]
            labels = encounter["outcomes"]
            forecasts = original[7]

        self._score_trials(forecasts, labels)
        self.total += 1
        sample = Example(
            action,
            inputs,
            labels,
            revision,
            loc,
            contact_point,
            binding=binding_key(args) if action.startswith("skill:") else "",
        )
        if trace := self.horizons.get(row):
            trace.sample = sample
            labels.update(trace.labels)
        elif action == "action:move_to" or action.startswith("skill:"):
            later = self.db.execute(
                "SELECT followup FROM transition_records WHERE id=?", (row,)
            ).fetchone()[0]
            labels.update(json.loads(later or "{}"))
        self.model.learn(sample)
        if self.training:
            self.training.remember(sample, row)
        # A skill can finish before the first combat packet arrives.
        if char.get("alive") and (
            action.startswith("skill:")
            or action == "action:reclaim_corpse"
            or labels.get("contact")
            or char.get("in_combat")
        ):
            self.pending[row] = (
                time.monotonic(),
                after["journal_id"],
                after["event_sequence"],
                sample,
                None,
            )
        return observations

    def _merge_followup(self, row, values):
        if self.training:
            self.training.followup(row, values)
        self.db.execute(
            "UPDATE transition_records SET "
            "followup=json_patch(coalesce(followup,'{}'),?) WHERE id=?",
            (_encode(values), row),
        )

    def _observe_combat(self, after):
        trace = self.commitment
        char = after.get("character") or {}
        if (
            char.get("guid") != self.owner
            or trace.journal != after.get("journal_id")
            or trace.cursor > after["event_sequence"]
            or not trace.observe(
                after, self.player.events(_EVENTS | {"melee", "spell_damage"}, after=trace.cursor)
            )
        ):
            self.commitment = None
            return
        if char.get("alive") and char.get("in_combat"):
            return
        sample = trace.result(char, time.monotonic())
        self.commitment = None
        self.db.execute("INSERT INTO commitments VALUES(?,?)", (trace.row, _encode(asdict(sample))))
        self.model.learn(sample)

    def follow(self, after):
        if self.commitment:
            self._observe_combat(after)
        # Observe through the fight. A long unresolved encounter is censored,
        # never marked safe just because an arbitrary timer expired.
        char = after.get("character") or {}
        now = time.monotonic()
        if self.unfinished_fight and (
            now - self.unfinished_fight.stamp >= 3 or not char.get("in_combat")
        ):
            self.horizons.pop(self.unfinished_fight.row, None)
            self.unfinished_fight = None
        if self.horizons:
            cursor = min(h.cursor for h in self.horizons.values())
            receipts = self.player.events(_EVENTS, after=cursor)
            for row, trace in list(self.horizons.items()):
                update = (
                    trace.observe(now, after, receipts) if char.get("guid") == self.owner else None
                )
                if update:
                    self._merge_followup(row, update)
                if update is None or trace.index == len(WINDOWS):
                    del self.horizons[row]
        for row, (stamp, journal, cursor, sample, clear) in list(self.pending.items()):
            if (
                char.get("guid") != self.owner
                or journal != after.get("journal_id")
                or now - stamp > MAX_FOLLOW_UP
            ):
                del self.pending[row]
                continue
            if char.get("alive"):
                clear = None if char.get("in_combat") else clear or now
                if clear is None or now - clear < CLEAR_SECONDS:
                    self.pending[row] = (stamp, journal, cursor, sample, clear)
                    continue
            del self.pending[row]
            events = self.player.events(_EVENTS, after=cursor)
            if not any(e["kind"] == "disconnected" for e in events):
                later = dict(
                    delayed_death=int(not char["alive"]),
                    delayed_credit=int(any(e["kind"] in _CREDIT for e in events)),
                )
                self._merge_followup(row, later)
                sample.outcomes.update(later)

    @asynccontextmanager
    async def watch(self):
        async def monitor():
            while True:
                await asyncio.sleep(0.5)
                if self.pending or self.horizons or self.unfinished_fight or self.commitment:
                    try:
                        self.follow(self.player.snapshot())
                    except Exception:
                        _LOG.exception("Could not resolve delayed outcomes")
                        self.commitment = None
                        self.pending.clear()
                        self.horizons.clear()

        worker = asyncio.create_task(monitor())
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            self.db.execute("UPDATE transition_records SET status='unknown' WHERE status IS NULL")
            self.db.close()
