#!/usr/bin/env python3
"""Compare matched elapsed fleet windows using local JSON logs only."""

from __future__ import annotations

import argparse
import heapq
import json
import math
import random
import statistics
import sys
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass
from dataclasses import field as state_field
from pathlib import Path

MAX_LINE = 2 * 1024 * 1024
CACHE_LIMIT = 4096
DEATH_DISTANCE = 50
DEATH_WINDOW = 15 * 60
ATTACK_WINDOW = 15
IDLE_GRACE = 60
BOOTSTRAP_DRAWS = 2000
LATENCY_BIN = 0.1
LATENCY_LIMIT = 600
HIST_SIZE = round(LATENCY_LIMIT / LATENCY_BIN) + 1
FAILURE_STATUSES = {"failed", "error", "blocked", "needs_replan", "timed_out", "rejected"}
STANCES = {"balanced", "cautious", "avoid_combat"}
TACTICS = {"proceed", "defer", "fight", "retreat", "reclaim"}
INTENTION_MODES = {"pursue", "investigate", "fallback"}
INTENTION_STATUSES = {"ready", "investigate", "reconsider"}
TRIAL_STATUSES = {
    "started",
    "pending",
    "accepted",
    "rejected",
    "expired_inconclusive",
    "expired_untested",
    "superseded",
    "insufficient_evidence",
    "inconclusive",
}
TRIAL_VERDICTS = {
    "improved",
    "not_improved",
    "regressed",
    "no_comparable_starter",
    "missing_candidate_evidence",
    "missing_starter_evidence",
    "metric_unavailable",
    "execution_failed",
}
MOVEMENT = {"move_sample", "move_finished", "move_cancelled", "move_interrupted", "road_finished"}
POSITION = MOVEMENT | {"entered_world", "teleported", "flight_arrived", "transport_map_changed"}
CLIENT_COUNTS = {
    "quest_accepted": "quests_accepted",
    "quest_kill": "quest_kill_credits",
    "quest_item": "quest_item_notices",
    "quest_complete": "quest_completions",
    "quest_rewarded": "quest_rewards",
    "resurrected": "resurrections",
    "spirit_released": "corpse_releases",
}
BASE_COUNTS = (
    *CLIENT_COUNTS.values(),
    "xp_log_awarded",
    "xp_gain_packets",
    "quest_reward_xp",
    "exploration_xp",
    "deaths",
    "multiattacker_deaths",
    "rapid_repeat_deaths",
    "rapid_post_resurrection_deaths",
    "deaths_with_known_position",
    "planner_replies",
    "planner_calls",
    "planner_errors",
    "deferred_pulls",
    "failed_actions",
    "recurring_failures",
    "wait_steps",
    "skill_trial_started",
    "skill_trial_accepted",
    "skill_trial_rejected",
    "skill_trial_inconclusive",
)


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def object_value(value):
    return value if isinstance(value, dict) else {}


def as_object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return object_value(value)


def guid(value):
    try:
        return (
            int(value, 16 if value.lower().startswith("0x") else 10)
            if isinstance(value, str)
            else value
        )
    except ValueError:
        return None


def label(value):
    return (
        value
        if isinstance(value, str)
        and value.isascii()
        and len(value) <= 48
        and (value.replace("_", "").replace("-", "").isalnum())
        else "other"
    )


def bounded_put(cache, key, value):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > CACHE_LIMIT:
        cache.popitem(last=False)


def category(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def quantile(histogram):
    if histogram is None or not (sized := sum(histogram)):
        return None
    target = math.ceil(0.95 * sized)
    seen = 0
    for index, count in enumerate(histogram):
        seen += count
        if seen >= target:
            return round(index * LATENCY_BIN, 1)
    raise AssertionError("inconsistent histogram")


@dataclass(slots=True)
class Source:
    path: Path
    start: float
    end: float
    first: float | None = None
    last: float | None = None
    malformed: int = 0
    regressed: int = 0
    missing: bool = False

    def records(self, kind):
        try:
            stream = self.path.open("rb")
        except FileNotFoundError:
            self.missing = True
            return
        with stream:
            while raw := stream.readline(MAX_LINE + 1):
                if len(raw) > MAX_LINE:
                    self.malformed += 1
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(MAX_LINE + 1)
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError):
                    self.malformed += 1
                    continue
                when = row.get("t") if isinstance(row, dict) else None
                if not number(when) or not isinstance(row.get("kind"), str):
                    self.malformed += 1
                    continue
                if self.last is not None and when < self.last:
                    self.regressed += 1
                self.first = when if self.first is None else min(self.first, when)
                # Preserve causal order through minor wall-clock jitter.
                self.last = when if self.last is None else max(self.last, when)
                if when >= self.end:
                    break
                yield self.last, kind, row

    def coverage(self, tolerance):
        return {
            "complete": (
                self.first is not None
                and self.first <= self.start + tolerance
                and self.last >= self.end - tolerance
                and not self.malformed
                and not self.regressed
            ),
            "start_offset_seconds": round(self.first - self.start, 3)
            if self.first is not None
            else None,
            "end_offset_seconds": round(self.last - self.end, 3) if self.last is not None else None,
            "missing": self.missing,
            "malformed_rows": self.malformed,
            "clock_regressions": self.regressed,
        }


@dataclass(slots=True)
class AgentWindow:
    start: float
    end: float
    player: int
    metrics: Counter = state_field(default_factory=lambda: Counter(dict.fromkeys(BASE_COUNTS, 0)))
    histograms: dict = state_field(default_factory=dict)
    alive: bool | None = None
    last_resurrection: float | None = None
    position: tuple[float, float] | None = None
    map_id: int | None = None
    attackers: OrderedDict = state_field(default_factory=OrderedDict)
    recent_deaths: deque = state_field(default_factory=lambda: deque(maxlen=CACHE_LIMIT))
    failures: OrderedDict = state_field(default_factory=OrderedDict)
    proof: OrderedDict = state_field(default_factory=OrderedDict)
    completed_calls: OrderedDict = state_field(default_factory=OrderedDict)
    prompt_capture: bool = False
    standing_control: bool = False
    activity: float | None = None
    idle: float = 0.0
    disconnect: float | None = None
    disconnected_seconds: float = 0.0

    def _busy(self, when, enabled):
        if enabled:
            self._idle_until(when)
        self.activity = when

    def _idle_until(self, when):
        if self.activity is not None:
            self.idle += max(0.0, when - max(self.start, self.activity + IDLE_GRACE))

    def _sample(self, field, value):
        if number(value) and value >= 0:
            histogram = self.histograms.setdefault(field, [0] * HIST_SIZE)
            index = min(HIST_SIZE - 1, math.ceil(value / LATENCY_BIN))
            histogram[index] += 1

    def _count(self, field, value=1):
        if number(value) and value >= 0:
            self.metrics[field] += value

    def _death(self, when, enabled):
        if enabled:
            self._count("deaths")
            if sum(seen >= when - ATTACK_WINDOW for seen in self.attackers.values()) >= 2:
                self._count("multiattacker_deaths")
            if self.last_resurrection is not None and when - self.last_resurrection <= 60:
                self._count("rapid_post_resurrection_deaths")
            if self.position is not None and self.map_id is not None:
                self._count("deaths_with_known_position")
                if any(
                    when - previous <= DEATH_WINDOW
                    and map_id == self.map_id
                    and math.dist(self.position, position) <= DEATH_DISTANCE
                    for previous, map_id, position in self.recent_deaths
                ):
                    self._count("rapid_repeat_deaths")
        while self.recent_deaths and when - self.recent_deaths[0][0] > DEATH_WINDOW:
            self.recent_deaths.popleft()
        if self.position is not None and self.map_id is not None:
            self.recent_deaths.append((when, self.map_id, self.position))

    def journal(self, now, row, inside):
        kind = row.get("kind")
        if kind in POSITION:
            if type(new_map := row.get("map", row.get("map_id"))) is int:
                if self.map_id != new_map:
                    self.position = None
                self.map_id = new_map
            position = object_value(row.get("position"))
            if all(number(position.get(axis)) for axis in ("x", "y")):
                self.position = (position["x"], position["y"])
        if kind == "entered_world":
            if self.disconnect is not None:
                self.disconnected_seconds += max(0, now - max(self.start, self.disconnect))
                self.disconnect = None
            if self.alive is not False:
                self.alive = None
            self.attackers.clear()
            self.last_resurrection = None
        elif kind in {"disconnected", "logged_out"} and self.disconnect is None:
            self.disconnect = now
        if kind == "resurrected":
            self.alive = True
            self.last_resurrection = now
            self.attackers.clear()
        if kind == "unit_changed" and guid(row.get("guid")) == self.player:
            health = row.get("health")
            if health == 0:
                if self.alive is True:
                    self._death(now, inside)
                self.alive = False
            elif self.alive is None and number(health) and health > 0:
                self.alive = True
        damage = row.get("damage")
        if kind in {"melee", "spell_damage"} and number(damage) and damage > 0:
            attacker, target = guid(row.get("attacker")), guid(row.get("target"))
            if (
                target == self.player
                and type(attacker) is int
                and attacker != self.player
                and self.alive is not False
            ):
                bounded_put(self.attackers, attacker, now)
            if self.player in (target, attacker):
                self._busy(now, inside)
        if kind in MOVEMENT or kind in {"action_sent", "cast_started", "entered_world"}:
            self._busy(now, inside)
        if not inside:
            return
        if kind in CLIENT_COUNTS:
            self._count(CLIENT_COUNTS[kind])
        if kind == "xp_gained":
            self._count("xp_gain_packets")
            self._count("xp_log_awarded", row.get("total_exp"))
        elif kind == "quest_rewarded":
            self._count("quest_reward_xp", row.get("experience_reward"))
        elif kind == "area_discovered":
            self._count("exploration_xp", row.get("experience"))

    def _failure(self, row, now, kind, inside):
        status = row.get("status")
        if kind == "step" and status not in FAILURE_STATUSES:
            return
        if inside:
            self._count("failed_actions")
        action = row.get("action") or row.get("skill")
        if action is None and kind == "invalid_action":
            response = as_object(row.get("response"))
            action = response.get("action") or response.get("skill")
            if isinstance(action, dict):
                action = action.get("name")
        if label(action) == "other":
            return
        key = (action, label(status or kind))
        if inside:
            previous = self.failures.get(key)
            if previous is not None and now - previous <= 300:
                self._count("recurring_failures")
        bounded_put(self.failures, key, now)

    def _prompt(self, row):
        messages = row.get("messages")
        if not isinstance(messages, list):
            return
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                parsed = as_object(msg.get("content"))
                if parsed:
                    break
        else:
            return
        self.prompt_capture = True
        self._count("audited_planner_inputs")
        if object_value(parsed.get("recalled_memory")).get("episode"):
            self._count("prompts_with_episode")
        for source in (parsed, object_value(parsed.get("task_observations"))):
            if stance := object_value(source.get("standing_policy")).get("stance"):
                self._count("stance_prompts." + category(stance, STANCES))
                self.standing_control = True
                break

    def _inference(self, role, row, duration, count=True):
        if count:
            self._count(role + "_inference_calls")
        if number(duration) and duration >= 0:
            self._count(role + "_measured_inference_calls")
            self._count(role + "_endpoint_seconds", duration)
        usage = object_value(row.get("usage")) or row
        for normalized, options in (
            ("prompt_tokens", ("prompt_tokens", "input_tokens")),
            ("generated_tokens", ("completion_tokens", "generated_tokens", "output_tokens")),
        ):
            value = next((usage[key] for key in options if number(usage.get(key))), None)
            if value is not None:
                self._count(role + "_" + normalized, value)
                self._count(role + "_" + normalized + "_samples")

    def _intention(self, row, inside):
        item = object_value(row.get("intention"))
        status = category(item.get("status"), INTENTION_STATUSES)
        proof = object_value(object_value(item.get("progress")).get("last_verified"))
        stamp = (proof.get("journal_id"), proof.get("sequence"))
        if inside:
            self._count("intention_status_events." + status)
            if isinstance(stamp[0], str) and type(stamp[1]) is int and stamp not in self.proof:
                self._count("intention_verified_receipts")
        if type(stamp[1]) is int and isinstance(stamp[0], str):
            bounded_put(self.proof, stamp, True)

    def audit(self, now, row, inside):
        kind = row.get("kind")
        run, decision = row.get("run"), row.get("decision_id")
        if type(run) is int and type(decision) is int:
            key = (run, decision)
            if kind == "model_call":
                bounded_put(self.completed_calls, key, now)
            elif kind == "planner":
                finished = self.completed_calls.pop(key, None)
                if inside and finished is not None:
                    self._sample("planner_reply_age_p95_seconds", now - finished)
        if kind in {"step", "invalid_action", "skill_stalled"}:
            self._failure(row, now, kind, inside)
        if kind in {"intention_selected", "intention_updated"}:
            self._intention(row, inside)
        if kind in {"step", "local_tactic", "reaction_step"} and row.get("action") not in {
            "wait",
            "wait_for_transport",
        }:
            self._busy(now, inside)
        if not inside:
            return
        if kind == "planner_input":
            self._prompt(row)
        elif kind == "planner":
            self._count("planner_replies")
            choice = as_object(row.get("response"))
            if stance := choice.get("stance"):
                self._count("stance_replies." + category(stance, STANCES))
            if mode := choice.get("intention_mode"):
                self._count("intention_replies." + category(mode, INTENTION_MODES))
        elif kind in {"model_call", "model_call_failed"}:
            duration = row.get("duration_seconds")
            self._count("planner_calls")
            self._inference("planner", row, duration, count=False)
            if kind == "model_call_failed":
                self._count("planner_errors")
            else:
                self._sample("planner_response_p95_seconds", duration)
        elif kind == "inference_admitted" and row.get("role") == "planner":
            self._sample("planner_queue_p95_seconds", row.get("queue_seconds"))
        elif kind in {"reflection_inference", "authoring_inference", "search_learner_call"}:
            role = {
                "reflection_inference": "reflection",
                "authoring_inference": "authoring",
                "search_learner_call": "map_search",
            }[kind]
            self._inference(role, row, row.get("request_seconds", row.get("duration_seconds")))
        elif kind in {"local_tactic", "tactic", "planner_request", "decision_superseded"}:
            self.standing_control = True
            if kind == "local_tactic":
                self._count("local_actions")
                self._count("local_tactics." + category(row.get("action"), TACTICS))
            elif kind == "tactic":
                self._count("tactic_choices." + category(row.get("tactic"), TACTICS))
                basis = row.get("basis")
                if basis in {"forced_safety", "failed_fight", "continuation"}:
                    self._count("tactic_basis." + basis)
                if basis in {"estimated_advantage", "exploratory_trial", "risk_avoidance"}:
                    self._count("changed_tactics")
                    self._count("tactic_basis." + basis)
            elif kind == "decision_superseded":
                self._count("superseded_replies")
        elif kind == "deferred":
            self._count("deferred_pulls")
        elif kind == "intention_blocked":
            self._count("intention_blocked")
        elif kind == "skill_trial":
            status = category(row.get("status"), TRIAL_STATUSES)
            self._count("trial_events." + status)
            if verdict := object_value(row.get("comparison")).get("verdict"):
                self._count("trial_verdicts." + category(verdict, TRIAL_VERDICTS))
            if status in {"started", "accepted", "rejected"}:
                self._count("skill_trial_" + status)
            elif status.startswith("expired") or status in {
                "insufficient_evidence",
                "inconclusive",
            }:
                self._count("skill_trial_inconclusive")
        if kind == "step" and row.get("action") == "wait":
            self._count("wait_steps")
            self._count("measured_wait_seconds", row.get("duration_seconds"))

    def finish(self, journal_until, complete, tolerance):
        if self.disconnect is not None:
            self.disconnected_seconds += max(0, journal_until - max(self.start, self.disconnect))
        inactivity_known = (
            complete and self.activity is not None and self.disconnected_seconds <= tolerance
        )
        if inactivity_known:
            self._idle_until(self.end)
        fmt = dict(self.metrics)
        for key, histogram in self.histograms.items():
            fmt[key] = quantile(histogram)
            fmt[key.removesuffix("_p95_seconds") + "_samples"] = sum(histogram)
        fmt.update(
            {
                "prompts_with_episode": fmt.get("prompts_with_episode", 0)
                if self.prompt_capture
                else None,
                "local_actions": fmt.get("local_actions", 0) if self.standing_control else None,
                "superseded_replies": fmt.get("superseded_replies", 0)
                if self.standing_control
                else None,
                "observed_action_inactivity_seconds": round(self.idle, 3)
                if inactivity_known
                else None,
                "disconnected_seconds": round(self.disconnected_seconds, 3),
            }
        )
        return {
            key: round(value, 3) if isinstance(value, float) else value
            for key, value in fmt.items()
        }


def metadata(root, start_override):
    def read(name):
        path = root / name
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            contents = stream.read(MAX_LINE + 1)
        if len(contents) > MAX_LINE:
            raise ValueError(f"{path} exceeds the metadata size limit")
        return json.loads(contents)

    run = object_value(read("run.json"))
    window = object_value(read("window.json")) or object_value(run.get("window"))
    start = (
        start_override
        if start_override is not None
        else window.get("start", run.get("window_start"))
    )
    if not number(start):
        raise ValueError(f"{root.name}: missing window start, pass an explicit start")
    end = window.get("end", run.get("window_end"))
    if end is not None and (not number(end) or end <= start):
        raise ValueError(f"{root.name}: invalid window end")
    roster = read("roster.json")
    if isinstance(roster, dict):
        roster = roster.get("characters")
    if roster is None:
        roster = run.get("characters")
    if not isinstance(roster, list) or not roster:
        raise ValueError(f"{root.name}: missing roster.json list or run.json characters")
    agents = []
    keys = set()
    slots = Counter()
    names = set()
    for row in roster:
        if not isinstance(row, dict):
            raise ValueError(f"{root.name}: invalid roster row")
        name = row.get("name")
        player = guid(row.get("guid"))
        race = label(row.get("race")).lower()
        class_name = label(row.get("class", row.get("class_type"))).lower()
        slot_key = (race, class_name)
        pair_id = row.get("pair_id", row.get("pair"))
        slots[slot_key] += 1
        slot = str(pair_id) if type(pair_id) in (int, str) else str(slots[slot_key])
        key = (*slot_key, "explicit" if pair_id is not None else "ordinal", slot)
        if (
            not isinstance(name, str)
            or not name
            or Path(name).name != name
            or name in {".", ".."}
            or name in names
            or type(player) is not int
            or player <= 0
            or key in keys
            or "other" in slot_key
        ):
            raise ValueError(f"{root.name}: invalid or duplicate roster entry")
        names.add(name)
        keys.add(key)
        agents.append((key, name, player))
    return {"start": start, "declared_end": end, "model": run.get("model"), "agents": agents}


def measure(root, config, offset, duration, tolerance):
    start = config["start"] + offset
    end = start + duration
    agents = {}
    for key, name, player in config["agents"]:
        directory = root / name
        journal = Source(directory / "client.jsonl", start, end)
        audit = Source(directory / "decisions.jsonl", start, end)
        observed = AgentWindow(start, end, player)
        for when, kind, row in heapq.merge(
            journal.records("journal"), audit.records("audit"), key=lambda entry: entry[0]
        ):
            inside = start <= row["t"] < end
            handler = observed.journal if kind == "journal" else observed.audit
            handler(when, row, inside)
        coverage = {"journal": journal.coverage(tolerance), "audit": audit.coverage(tolerance)}
        complete = all(row["complete"] for row in coverage.values())
        metrics = observed.finish(min(end, journal.last or start), complete, tolerance)
        complete &= metrics["disconnected_seconds"] <= tolerance
        agents[key] = (
            {
                "agent": name,
                "race": key[0],
                "class": key[1],
                "pairing": key[2],
                "pair": key[3],
                "complete": complete,
                "coverage": coverage,
                "metrics": metrics,
            },
            observed.histograms,
        )
    return {
        "run": root.name,
        "model": config["model"],
        "start": start,
        "end": end,
        "beyond_declared_end": config["declared_end"] is not None and end > config["declared_end"],
    }, agents


def totals(agents):
    results = Counter()
    coverage = Counter()
    histograms = {}
    for row, distributions in agents:
        for field, value in row["metrics"].items():
            if value is not None and "_p95_seconds" not in field:
                results[field] += value
                coverage[field] += 1
        for field, counts in distributions.items():
            if field not in histograms:
                histograms[field] = list(counts)
            else:
                for index, count in enumerate(counts):
                    histograms[field][index] += count
            coverage[field] += 1
    return {
        "metrics": {key: round(value, 3) for key, value in results.items()}
        | {key: quantile(counts) for key, counts in histograms.items()},
        "agents_with_measurement": dict(coverage),
    }


def comparison(pairs, seed):
    data = defaultdict(list)
    for a, b in pairs:
        for metric in a:
            if a[metric] is not None and b.get(metric) is not None:
                data[metric].append(b[metric] - a[metric])
    return {metric: uncertainty(values, seed) for metric, values in sorted(data.items())}


def uncertainty(deltas, seed):
    n = len(deltas)
    interval = None
    if n >= 2:
        generator = random.Random(seed)
        resampled = sorted(
            statistics.mean(generator.choices(deltas, k=n)) for _ in range(BOOTSTRAP_DRAWS)
        )
        interval = [round(resampled[int(p * (BOOTSTRAP_DRAWS - 1))], 3) for p in (0.025, 0.975)]
    return {"pairs": n, "mean_delta": round(statistics.mean(deltas), 3), "bootstrap_95": interval}


def report(roots, metadata_rows, offset, duration, tolerance, seed):
    (ref_info, ref), (cmp_info, cmp) = [
        measure(root, meta, offset, duration, tolerance)
        for root, meta in zip(roots, metadata_rows, strict=True)
    ]
    rows = []
    pairs = []
    groups = defaultdict(list)
    for key in sorted(ref.keys() | cmp.keys()):
        a = ref[key][0] if key in ref else None
        b = cmp[key][0] if key in cmp else None
        complete = bool(a and b and a["complete"] and b["complete"])
        delta = {}
        if complete:
            for field, value in a["metrics"].items():
                other = b["metrics"].get(field)
                if value is not None and other is not None:
                    delta[field] = round(other - value, 3)
            pair = (a["metrics"], b["metrics"])
            pairs.append(pair)
            groups["/".join(key[:2])].append(pair)
        rows.append(
            {
                "race": key[0],
                "class": key[1],
                "pairing": key[2],
                "slot": key[3],
                "reference": a,
                "comparison": b,
                "included": complete,
                "delta": delta,
            }
        )
    return {
        "window": {
            "elapsed_offset_seconds": offset,
            "duration_seconds": duration,
            "coverage_tolerance_seconds": tolerance,
        },
        "reference": ref_info
        | {"complete_agents": sum(row[0]["complete"] for row in ref.values())},
        "comparison": cmp_info
        | {"complete_agents": sum(row[0]["complete"] for row in cmp.values())},
        "paired_complete": len(pairs),
        "matched_aggregate": {
            "reference": totals(
                ref[key]
                for key in ref
                if key in cmp and ref[key][0]["complete"] and cmp[key][0]["complete"]
            ),
            "comparison": totals(
                cmp[key]
                for key in cmp
                if key in ref and ref[key][0]["complete"] and cmp[key][0]["complete"]
            ),
        },
        "paired_deltas": comparison(pairs, seed),
        "by_race_class": {group: comparison(part, seed) for group, part in sorted(groups.items())},
        "pairs": rows,
        "measurement": {
            "direction": "comparison minus reference",
            "coverage": "streams bracket the window without long explicit disconnects",
            "pairing": "explicit IDs or roster order within race/class, using complete pairs only",
            "bootstrap": "95% percentile resampling of observed pairs, conditional on this cohort",
            "bootstrap_seed": seed,
            "xp": "XP-log, quest-reward and discovery receipts may overlap",
            "inactivity": "seconds more than 60s after an observable action",
            "latency": "0.1s upper-bound bins, with a final bin for durations at or above 600s",
            "inference": "measured calls can overlap, and token samples show coverage",
            "death": "first player zero-health update per life, 50 yd/15 min for repeats",
            "multiattacker": "two or more positive damage sources in the last 15s of this life",
            "deferred_pulls": "requested pulls declined by local policy before dispatch",
            "recurring_failures": "same failed action and status within previous five minutes",
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Each run has window.json with Unix-second start/end and a roster.json list "
            "(or run.json.characters). Roster rows contain name, guid, race and class. "
            "Optional pair_id matches within race/class. Each name directory contains "
            "client.jsonl and decisions.jsonl. The report is written as JSON to stdout."
        ),
    )
    parser.add_argument("reference", type=Path)
    parser.add_argument("comparison", type=Path)
    parser.add_argument("--minutes", type=float, help="length of each elapsed window")
    parser.add_argument("--offset-minutes", type=float, default=0)
    parser.add_argument("--coverage-tolerance", type=float, default=30, help="seconds")
    parser.add_argument(
        "--reference-start", type=float, help="override the reference Unix timestamp"
    )
    parser.add_argument(
        "--comparison-start", type=float, help="override the comparison Unix timestamp"
    )
    parser.add_argument("--seed", type=int, default=2301, help="paired-bootstrap seed")
    args = parser.parse_args(argv)
    try:
        roots = (args.reference, args.comparison)
        meta = [metadata(roots[0], args.reference_start), metadata(roots[1], args.comparison_start)]
        offset = 60 * args.offset_minutes
        if args.minutes is not None:
            duration = 60 * args.minutes
        elif all(row["declared_end"] is not None for row in meta):
            duration = min(row["declared_end"] - row["start"] for row in meta) - offset
        else:
            raise ValueError("pass --minutes if either run has no declared end")
        if not all(number(n) for n in (offset, duration, args.coverage_tolerance)) or (
            offset < 0 or duration <= 0 or not 0 <= args.coverage_tolerance < duration
        ):
            raise ValueError(
                "use a positive duration and nonnegative offset and coverage tolerance"
            )
        json.dump(
            report(roots, meta, offset, duration, args.coverage_tolerance, args.seed),
            sys.stdout,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        sys.stdout.write("\n")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
