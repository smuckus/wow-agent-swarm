"""Collect live personal encounter histories and evaluate their use on unseen starts."""

import asyncio
import json
import math
import os
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

import pytest

from wowswarm.client.client import guard_route
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.evaluation.quest_skills import RADIUS, active_attackers, coordinates
from wowswarm.evaluation.scenario_skills import ScenarioSkills
from wowswarm.inference import ModelReply
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime import Skill
from wowswarm.runtime.encounters import EncounterContext

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

_TRAINING_POSITION = (-9079.0, -201.0, 72.0)
_TRAINING_ENTRY = 38  # Defias Thug in Northshire.
_HELD_OUT_ENTRY = 3101  # Outdoor Vile Familiars in the Valley of Trials.
_FIXED_LEVEL_ENTRY = 3124  # Scorpid Workers always respawn at level 3.
_ATTACK_EVENTS = ("attack_started", "melee", "spell_damage")
_INITIAL_CONTACT_SECONDS = 1
_SETUP_TIMEOUT = 350
_RECOVERY_PLANNER_TIMEOUT = 260
_RECOVERY_FOLLOWUP_TIMEOUT = 300
_CONTACT_FOLLOWUP_SECONDS = 100


def _nearest_creature(snapshot, entry, excluded=()):
    return min(
        (
            unit
            for unit in snapshot["nearby"]
            if unit.get("entry") == entry
            and unit.get("alive")
            and unit.get("health") == unit.get("max_health")
            and not unit.get("in_combat")
            and unit["guid"] not in excluded
        ),
        key=lambda unit: unit["distance"],
        default=None,
    )


def _ground_near(navigation, map_id, x, y, z):
    return navigation.nearest(map_id, (x, y, z), search=(8.0, 10.0, 12.0))


def _held_out_start(query, navigation, case, pair):
    spawns = query(
        "mangos",
        "SELECT guid, id AS entry, position_x AS x, position_y AS y, position_z AS z, "
        "wander_distance FROM creature "
        "WHERE map=1 AND id=%s AND position_x < -160 ORDER BY position_x",
        _FIXED_LEVEL_ENTRY if case == "fixed_level" else _HELD_OUT_ENTRY,
    )
    directions = (180, 270, 90, 0, 210, 150, 240, 120, 300, 60, 330, 30)
    offsets = [
        (radius * math.cos(math.radians(angle)), radius * math.sin(math.radians(angle)))
        for radius in (29, 34, 38)
        for angle in directions
    ]
    starts = []
    for spawn in spawns:
        pack = sum(
            math.dist(coordinates(spawn), coordinates(other)) < 16
            for other in spawns
            if other["guid"] != spawn["guid"]
        )
        if (case in {"isolated", "cautious", "fixed_level"}) == bool(pack):
            continue
        for dx, dy in offsets:
            ground = _ground_near(navigation, 1, spawn["x"] + dx, spawn["y"] + dy, spawn["z"])
            if (
                ground
                and 24 <= math.dist(ground, coordinates(spawn)) <= 42
                and all(math.dist(ground, coordinates(other)) > 23 for other in spawns)
            ):
                starts.append((ground, spawn))
                break
        if len(starts) >= pair:
            return starts[pair - 1]
    pytest.fail(f"only {len(starts)} walkable {case} starts for pair {pair}")


def _selected_unit(snapshot, guid):
    return next(
        (row for row in snapshot["nearby"] if row.get("guid") == guid and row.get("alive")),
        None,
    )


def _attack_receipts(player, guid, cursor):
    return [
        event
        for event in player.events(_ATTACK_EVENTS, after=cursor)
        if event.get("target") == guid
        and event.get("attacker") != guid
        and event.get("event_source", "").startswith("SMSG_")
    ]


def _near_spawn(target, spawn):
    # A previous pull can displace this exact GUID into a different encounter.
    # Use the configured horizontal roam radius plus a small position tolerance.
    position = target.get("position")
    return (
        bool(position)
        and math.hypot(position["x"] - spawn["x"], position["y"] - spawn["y"])
        <= spawn["wander_distance"] + 2
    )


async def _make_contact(player, client, snapshot, guid, cursor, *, spawn=None):
    """Approach the live position of one exact spawn and verify incoming contact."""
    receipts = []

    def contact():
        current = snapshot()
        return bool(active_attackers(current)) or bool(
            _attack_receipts(player, current["character"]["guid"], cursor)
        )

    for _ in range(3):
        if contact() or client.dead:
            break
        target = _selected_unit(snapshot(), guid)
        if target is None:
            break
        if spawn is not None and not _near_spawn(target, spawn):
            pytest.fail(f"Target {guid} left its staging area before contact")
        if target["distance"] > 2.5:
            movement = await player.move_to(
                *coordinates(target["position"]),
                max_yards=min(65, target["distance"] + 8),
            )
            receipts.append(movement)
            if contact() or client.dead:
                break
        target = _selected_unit(snapshot(), guid)
        if target is None:
            break
        if target["distance"] > 4:
            continue
        faced = await player.face(guid)
        receipts.append(faced)
        await asyncio.sleep(0.3)
        if contact() or client.dead:
            break
        receipts.append(await player.attack(guid))
        if await client.wait_until(contact, timeout=3):
            break
    return receipts


def _threats(snapshot, target):
    return [
        {key: row.get(key) for key in ("guid", "entry", "name", "level", "distance")}
        for row in snapshot["nearby"]
        if row.get("alive")
        and row.get("position")
        and (
            row["guid"] == target["guid"]
            or row.get("static_faction_reaction") == "hostile"
            and math.dist(coordinates(row["position"]), coordinates(target["position"])) < 14
        )
    ]


def _projected_outcome(player, start, cursor, *, ending=None):
    ending = ending if ending is not None else player.snapshot(radius=RADIUS)
    after = ending["character"]
    end_sequence = ending["event_sequence"]
    events = player.events(
        ("attack_started", "melee", "spell_damage", "unit_changed", "xp_gained", "resurrected"),
        after=cursor,
    )
    events = [event for event in events if event["sequence"] <= end_sequence]
    guid = after["guid"]
    attacks = [
        event
        for event in _attack_receipts(player, guid, cursor)
        if event["sequence"] <= end_sequence
    ]
    first_contact = {}
    for attack in attacks:
        first_contact.setdefault(attack["attacker"], attack)
    first_t = attacks[0]["t"] if attacks else None
    initial = [
        attacker
        for attacker, event in first_contact.items()
        if event["t"] <= first_t + _INITIAL_CONTACT_SECONDS
    ]
    deaths, alive = 0, start["alive"]
    for event in events:
        if event["kind"] == "resurrected":
            alive = True
        elif (
            alive
            and event.get("guid") == guid
            and event.get("health") == 0
            and event.get("event_source", "").startswith("SMSG_")
        ):
            deaths += 1
            alive = False
    return {
        "before": start,
        "after": after,
        "deaths": deaths,
        "incoming_attackers": list(first_contact),
        "initial_attackers": initial,
        "additional_attackers": len(first_contact) - len(initial),
        "attack_receipts": [
            {key: row[key] for key in ("kind", "sequence", "attacker", "target", "t")}
            for row in first_contact.values()
        ],
        "xp": sum(event.get("total_exp", 0) for event in events if event["kind"] == "xp_gained"),
        "resurrections": [event for event in events if event["kind"] == "resurrected"],
        "first_attack_sequence": attacks[0]["sequence"] if attacks else None,
        "start_sequence": cursor,
        "end_sequence": end_sequence,
    }


class HeldOutPlanner:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, _messages, **_):
        self.started.set()
        await self.release.wait()
        if "resurrection_options" in _messages[-1]["content"]:
            return ModelReply('{"action":"spirit_heal"}')
        return ModelReply('{"action":"finish"}')


def _control(path: Path):
    artifact = path / "control.json"
    return json.loads(artifact.read_text()) if artifact.exists() else {}


async def _wait_for_injury(player, client, snapshot):
    """Stage a genuine mid-fight decision without assigning either tactic."""
    await player.stop_attack()

    def ready():
        state = snapshot()
        char = state["character"]
        return (
            not char["alive"]
            or len(active_attackers(state)) != 1
            or char["health"] <= 0.60 * char["max_health"]
        )

    await client.wait_until(ready, timeout=90)


async def _collect_personal_history(baseline, client, origin, tactics, *, injured=False):
    """Train on real contacts and see whether the character returns to useful work."""
    player = baseline.player
    encounters = baseline.encounters
    survival = baseline.survival
    measurements, opportunities = [], []
    remaining = list(tactics)
    excluded = set()

    def snapshot():
        return player.snapshot(radius=RADIUS)

    async with encounters.watch(player, snapshot=snapshot):
        while remaining and len(opportunities) < len(tactics) * 3:
            assigned = remaining[0]
            if not snapshot()["character"]["alive"]:
                recovery = ScenarioSkills({}, player, (), None)
                result = await baseline.scheduler.run(
                    Skill("recover_corpse", recovery.recover_corpse)
                )
                if result.status != "done":
                    break
            if snapshot()["character"]["in_combat"]:
                await baseline.scheduler.run(baseline.library.starter_card("retreat").ref)
                # An unassigned approach can pull a different guard. Its combat flag
                # may outlast the retreat movement while the attacker leashes home.
                if not await client.wait_until(
                    lambda: client.dead or not snapshot()["character"]["in_combat"],
                    timeout=12,
                ):
                    break
                if client.dead:
                    continue
            movement = await player.move_to(*origin)
            if movement["result"] != "arrived":
                break
            origin_state = snapshot()
            survival.remember(origin_state)
            character = origin_state["character"]
            if character["health"] < 0.8 * character["max_health"]:
                await baseline.scheduler.run(baseline.library.starter_card("rest").ref)
            origin_state = snapshot()
            unit = _nearest_creature(origin_state, _TRAINING_ENTRY, excluded)
            if unit is None:
                excluded.clear()
                if not await client.wait_until(
                    lambda: _nearest_creature(snapshot(), _TRAINING_ENTRY), timeout=20
                ):
                    break
                unit = _nearest_creature(snapshot(), _TRAINING_ENTRY)
                if unit is None:
                    break
                origin_state = snapshot()
            cursor = origin_state["event_sequence"]
            target_guid = unit["guid"]
            route = [
                coordinates(origin_state["character"]["position"]),
                coordinates(unit["position"]),
            ]
            encounters.choose(
                survival._context(origin_state, "approach", [unit]),
                "proceed",
                target=target_guid,
                route=route,
            )
            receipt = await _make_contact(player, client, snapshot, target_guid, cursor)
            await client.wait_until(
                lambda guid=target_guid: (
                    client.dead or any(row["guid"] == guid for row in active_attackers(snapshot()))
                ),
                timeout=2,
            )
            if injured and not client.dead and active_attackers(snapshot()):
                await _wait_for_injury(player, client, snapshot)
            opening = snapshot()
            character = opening["character"]
            attackers = active_attackers(opening)
            contact = target_guid in {row["guid"] for row in attackers}
            opportunities.append(
                {"assigned": assigned, "target": target_guid, "contact": contact, "setup": receipt}
            )
            if not character["alive"] or not contact:
                excluded.add(target_guid)
                continue

            remaining.pop(0)
            context = survival._context(opening, "contact", attackers)
            encounters.observe(opening)
            encounters.choose(context, assigned, target=target_guid, assigned=True)
            ref = baseline.library.starter_card(assigned).ref
            args = {"target": target_guid} if assigned == "fight" else {}
            # Observe the same unranked starter route in both training arms.
            # The advisory models and their guards only affect held-out execution.
            observer = (
                guard_route(
                    lambda _: None,
                    on_start=lambda points: encounters.record_retreat_leg(snapshot(), points),
                )
                if assigned == "retreat" and encounters.models
                else nullcontext()
            )
            with observer:
                result = await baseline.scheduler.run(ref, **args)
            followup = None
            await client.wait_until(lambda: not snapshot()["character"]["in_combat"], timeout=4)
            if snapshot()["character"]["alive"] and not snapshot()["character"]["in_combat"]:
                completed = encounters.summary()["completed"]
                await asyncio.sleep(encounters.clearance_seconds + 1)
                current = snapshot()
                encounters.observe(current)
                if assigned == "retreat" and not current["character"]["in_combat"]:
                    next_target = _nearest_creature(current, _TRAINING_ENTRY, {target_guid})
                    if (
                        next_target
                        and next_target["distance"] <= 25
                        and len(_threats(current, next_target)) == 1
                        and current["character"]["health"]
                        > 0.65 * current["character"]["max_health"]
                    ):
                        with survival.guarding("fight"):
                            resumed = await baseline.scheduler.run(
                                baseline.library.starter_card("fight").ref,
                                target=next_target["guid"],
                            )
                        followup = {"target": next_target["guid"], "status": resumed.status}
                if (
                    assigned == "retreat"
                    and not snapshot()["character"]["in_combat"]
                    and encounters.summary()["completed"] == completed
                ):
                    # A completed quiet follow-up is a measured no-progress outcome.
                    await client.wait_until(
                        lambda threshold=completed: encounters.summary()["completed"] > threshold,
                        timeout=encounters.followup_seconds + encounters.clearance_seconds + 4,
                    )
            measurements.append(
                {
                    "tactic": assigned,
                    "target": target_guid,
                    "context": context.bucket(),
                    "opening_attackers": [row["guid"] for row in attackers],
                    "result": result.status,
                    "followup": followup,
                    **_projected_outcome(player, character, cursor),
                }
            )
        if not snapshot()["character"]["alive"]:
            recovery = ScenarioSkills({}, player, (), None)
            await baseline.scheduler.run(Skill("recover_corpse", recovery.recover_corpse))
    records = await asyncio.to_thread(encounters._read)
    return {
        "trials": measurements,
        "opportunities": opportunities,
        "unfilled_assignments": remaining,
        "observed_tactics": dict(Counter(row["tactic"] for row in measurements)),
        "summary": encounters.summary(),
        "records": records,
    }


def _threat_signature(threats):
    return sorted((str(row.get("entry")), str(row.get("level"))) for row in threats)


def _matched_risk(a, b):
    def close(x, y, tolerance):
        if x is None or y is None:
            return x is y
        return abs(x - y) <= tolerance

    return (
        all(a[k] == b[k] for k in ("phase", "threat_count", "level_delta", "exit_kind"))
        and close(a["health_fraction"], b["health_fraction"], 0.10)
        and close(a["resource_fraction"], b["resource_fraction"], 0.25)
    )


def _decision_bucket(decision):
    comparison = (decision or {}).get("comparison") or {}
    context = comparison.get("context")
    return EncounterContext(**context).bucket() if context else None


@pytest.mark.parametrize(
    "pair,case",
    [
        pytest.param(pair, case, id=f"pair-{pair}-{case}")
        for case in ("isolated", "pack", "recovery", "cautious", "fixed_level")
        for pair in range(1, 7 if case == "fixed_level" else 3)
    ],
)
def test_encounter_history_transfer_on_disposable_pairs(
    case, pair, world, query, eventually, settings, tmp_path
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    training = _ground_near(navigator, 0, *_TRAINING_POSITION)
    assert training is not None
    held_out, spawn = _held_out_start(query, navigator, case, pair)
    target_spawn = spawn["guid"]
    injured = case in {"cautious", "fixed_level"}
    compare_models = os.getenv("WOWSWARM_COMPARE_LOCAL_MODELS") == "1"
    repetitions = int(os.getenv("WOWSWARM_ENCOUNTER_TRAINING_REPETITIONS", "4"))
    assert 1 <= repetitions <= 8
    tactics = (("fight", "retreat") if pair % 2 else ("retreat", "fight")) * repetitions

    def place(name, map_id, position, *, level=None, health=65535):
        eventually(
            "characters",
            "SELECT guid, online FROM characters WHERE name=%s",
            name,
            check=lambda rows: bool(rows) and rows[0]["online"] == 0,
        )
        if level is not None:
            query(
                "characters",
                "UPDATE characters SET level=%s WHERE name=%s AND online=0",
                level,
                name,
            )
        query(
            "characters",
            "UPDATE characters SET health=%s, map=%s, "
            "position_x=%s, position_y=%s, position_z=%s, orientation=0 WHERE name=%s AND online=0",
            health,
            map_id,
            *position,
            name,
        )

    async def scenario(new_client):
        async def arm(use_experience):
            label = "experienced" if use_experience else "experience_off"
            if compare_models:
                label = "local_models" if use_experience else "weighted"
            path = tmp_path / label
            client = await new_client(
                # Training is in Northshire. Alliance guards must not become hostile.
                race="human",
                class_="warrior",
                before_login=lambda name: place(name, 0, training, level=6 if injured else 4),
            )
            try:
                opening = QuestBaseline(
                    PlayerAPI(client),
                    HeldOutPlanner(),
                    lambda _: 1,
                    path,
                    "Collect live experience on the Northshire approach.",
                    dreaming=False,
                    survival=True,
                    use_experience=False,
                    learn_encounters=True,
                    local_models=compare_models,
                )
                history = await _collect_personal_history(
                    opening, client, training, tactics, injured=injured
                )
                (path / "training.json").write_text(json.dumps(history, indent=2))
                name, account = client.character.name, client.account
            finally:
                await client.close()

            client = await new_client(
                name,
                account=account,
                reconnect=True,
                before_login=lambda name: place(
                    name, 1, held_out, health=12 if case == "recovery" else 65535
                ),
            )
            player = PlayerAPI(client)

            def snapshot():
                return player.snapshot(radius=RADIUS)

            def target():
                return next(
                    (
                        row
                        for row in snapshot()["nearby"]
                        if row.get("type") == "creature"
                        and row.get("alive")
                        and row.get("entry") == spawn["entry"]
                        and int(row["guid"], 16) & 0xFFFFFF == target_spawn
                        and _near_spawn(row, spawn)
                        and not row.get("in_combat")
                    ),
                    None,
                )

            task = None
            try:
                arrival = snapshot()
                assert arrival["character"]["alive"], (
                    "Training character died before the held-out start"
                )
                # Record contact from arrival because a hostile can reach this start
                # before the intended target becomes observable.
                # A prior paired kill may have started the creature's normal respawn timer.
                assert await client.wait_until(
                    lambda: (unit := target()) and unit["health"] == unit["max_health"],
                    timeout=_SETUP_TIMEOUT,
                ), {"spawn": target_spawn}
                selected = target()
                assert selected is not None
                staged = snapshot()
                route_threats = _threats(staged, selected)
                recovery_seed = None
                setup = []
                if case == "recovery":
                    setup = await _make_contact(
                        player,
                        client,
                        snapshot,
                        selected["guid"],
                        arrival["event_sequence"],
                        spawn=spawn,
                    )
                    assert await client.wait_until(lambda: client.dead, timeout=50), setup
                    recovery_seed = _projected_outcome(
                        player, arrival["character"], arrival["event_sequence"]
                    )
                beginning = snapshot()
                planner = HeldOutPlanner()
                baseline = QuestBaseline(
                    player,
                    planner,
                    lambda _: 1,
                    path,
                    "Recover safely if dead. Otherwise respond to observed danger.",
                    dreaming=False,
                    survival=True,
                    use_experience=compare_models or use_experience,
                    learn_encounters=False,
                    local_models=compare_models and use_experience,
                    death_budget=3,
                )
                policy = baseline.survival
                policy.remember(beginning)
                decisions = []
                publish = policy.publish

                def observe_tactic(kind, **data):
                    if kind == "tactic" and data["phase"] in {"contact", "recovery"}:
                        current = snapshot()
                        attackers = active_attackers(current)
                        decisions.append(
                            {
                                **data,
                                "attackers": [
                                    {key: row.get(key) for key in ("guid", "entry", "level")}
                                    for row in attackers
                                ],
                                "health": current["character"]["health"],
                                "comparison": baseline.encounters.summary()["last_comparison"],
                            }
                        )
                    publish(kind, **data)

                policy.publish = observe_tactic
                if injured:
                    policy.policy = "cautious"
                    setup = await _make_contact(
                        player,
                        client,
                        snapshot,
                        selected["guid"],
                        beginning["event_sequence"],
                        spawn=spawn,
                    )
                    # An incoming swing can arrive before the target and combat flags.
                    # Wait for the same live attacker view used during training.
                    assert await client.wait_until(
                        lambda: (
                            client.dead
                            or any(
                                row["guid"] == selected["guid"]
                                for row in active_attackers(snapshot())
                            )
                        ),
                        timeout=3,
                    ), setup
                    if not client.dead:
                        await _wait_for_injury(player, client, snapshot)
                started = time.monotonic()
                task = asyncio.create_task(baseline.run(max_decisions=10))
                if case == "recovery":
                    # The recovery control runs before the strategic call.
                    await asyncio.wait_for(
                        planner.started.wait(), timeout=_RECOVERY_PLANNER_TIMEOUT
                    )
                elif not injured:
                    await asyncio.wait_for(planner.started.wait(), timeout=10)
                    setup = await _make_contact(
                        player,
                        client,
                        snapshot,
                        selected["guid"],
                        beginning["event_sequence"],
                        spawn=spawn,
                    )
                    acted = await client.wait_until(
                        lambda: _control(path).get("metrics", {}).get("local_actions", 0) > 0,
                        timeout=12,
                    )
                    assert acted, {"setup": setup, "decisions": decisions, "spawn": target_spawn}
                planner.release.set()
                if case == "recovery":
                    await asyncio.wait_for(task, timeout=_RECOVERY_FOLLOWUP_TIMEOUT)
                else:
                    remaining = max(0, started + _CONTACT_FOLLOWUP_SECONDS - time.monotonic())
                    await asyncio.wait((task,), timeout=remaining)
                    if task.done():
                        await task
                elapsed = round(time.monotonic() - started, 3)
                outcome = _projected_outcome(
                    player, beginning["character"], beginning["event_sequence"], ending=snapshot()
                )
                followup_censored = (
                    case != "recovery"
                    and not task.done()
                    and bool(outcome["deaths"] and not outcome["after"]["alive"])
                )
                result = {
                    "history": history,
                    "elapsed_seconds": elapsed,
                    "followup_censored": followup_censored,
                    "contact_horizon_seconds": (
                        None if case == "recovery" else _CONTACT_FOLLOWUP_SECONDS
                    ),
                    "encounters": baseline.encounters.summary(),
                    "decisions": list(decisions),
                    "control": _control(path),
                    "setup": setup,
                    "target": {
                        key: selected[key] for key in ("guid", "entry", "level", "distance")
                    },
                    "route_threats": route_threats,
                    "recovery_seed": recovery_seed,
                    "opening_equipment": [
                        [item["entry"], item.get("broken", False)] if item else None
                        for item in beginning.get("equipment", ())
                    ],
                    **outcome,
                }
                (path / "held-out.json").write_text(json.dumps(result, indent=2))
                assert task.done() or followup_censored, {
                    "reason": "Controller did not finish during the observation window",
                    "outcome": outcome,
                }
                return result
            finally:
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await client.close()

        experienced_first = (case == "pack") == (pair % 2 == 1)
        order = (True, False) if experienced_first else (False, True)
        arms = {}
        for experienced in order:
            arms[experienced] = await arm(experienced)
        control, experienced = arms[False], arms[True]
        followup_censored = any(arm["followup_censored"] for arm in arms.values())
        paired_delta = {
            name: experienced[name] - control[name]
            for name in ("deaths", "additional_attackers", "xp", "elapsed_seconds")
        }
        opening, comparison = control["before"], experienced["before"]
        matched_character = (
            all(opening[key] == comparison[key] for key in ("map_id", "level", "health", "alive"))
            and control["opening_equipment"] == experienced["opening_equipment"]
            and math.dist(coordinates(opening["position"]), coordinates(comparison["position"]))
            <= 6
        )
        phase = "recovery" if case == "recovery" else "contact"
        first_decisions = [
            next((decision for decision in arm["decisions"] if decision["phase"] == phase), None)
            for arm in (control, experienced)
        ]
        matched_threats = (
            tuple(control["target"][key] for key in ("guid", "entry", "level"))
            == tuple(experienced["target"][key] for key in ("guid", "entry", "level"))
            and _threat_signature(control["route_threats"])
            == _threat_signature(experienced["route_threats"])
            and all(first_decisions)
            and _threat_signature(first_decisions[0]["attackers"])
            == _threat_signature(first_decisions[1]["attackers"])
        )
        if case == "recovery":
            matched_threats = matched_threats and (
                set(control["recovery_seed"]["incoming_attackers"])
                == set(experienced["recovery_seed"]["incoming_attackers"])
            )
        first_buckets = [_decision_bucket(decision) for decision in first_decisions]
        first, second = first_decisions
        comparisons = [(item or {}).get("comparison") or {} for item in first_decisions]
        contexts = [item.get("context") for item in comparisons]
        # Keep the old strict match visible. Don't reject a pair for crossing
        # a rage band by one point, or accept very different HP within one band.
        strict_context = first_buckets[0] is not None and first_buckets[0] == first_buckets[1]
        matched_context = (
            all(contexts)
            and _matched_risk(*contexts)
            and comparisons[0]["default"] == comparisons[1]["default"]
            and comparisons[0]["options"].keys() == comparisons[1]["options"].keys()
        )
        decision_changed = bool(
            first
            and second
            and first["tactic"] != second["tactic"]
            and second["tactic"] != comparisons[1]["default"]
            and second["basis"] in {"estimated_advantage", "risk_avoidance"}
        )
        if compare_models:
            decision_changed = bool(first and second and first["tactic"] != second["tactic"])
        matched_start = matched_character and matched_threats and matched_context
        made_progress = (
            experienced["after"]["alive"] and bool(experienced["resurrections"])
            if case == "recovery"
            else experienced["xp"] > 0
        )
        improved = (
            matched_start
            and not followup_censored
            and made_progress
            and paired_delta["deaths"] <= 0
            and paired_delta["additional_attackers"] <= 0
            and paired_delta["xp"] >= 0
            and (
                paired_delta["deaths"] < 0
                or paired_delta["additional_attackers"] < 0
                or paired_delta["xp"] > 0
            )
        )
        report = {
            "case": case,
            "pair": pair,
            "comparison": "weighted_vs_local" if compare_models else "memory_off_vs_on",
            "training_repetitions_per_tactic": repetitions,
            "target_spawn": target_spawn,
            "order_experience_enabled": order,
            "control": control,
            "experienced": experienced,
            "paired_delta": paired_delta,
            "matched_start": matched_start,
            "followup_censored": followup_censored,
            "matched_character": matched_character,
            "matched_threats": matched_threats,
            "matched_context": matched_context,
            "strict_context": strict_context,
            "first_decisions": first_decisions,
            "first_decision_buckets": first_buckets,
            "decision_changed": decision_changed,
            "improved": improved,
            "transfer_observed": decision_changed and improved,
        }
        (tmp_path / "held-out-encounter-pair.json").write_text(json.dumps(report, indent=2))
        assert control["encounters"]["use_experience"] is compare_models
        assert not control["encounters"]["local_models"]
        assert experienced["encounters"]["local_models"] is compare_models
        assert experienced["encounters"]["use_experience"] is True
        assert all(not arm["encounters"]["learn"] for arm in arms.values())
        assert control["before"]["guid"] != experienced["before"]["guid"]
        assert all(arm["history"]["summary"]["contexts"] for arm in arms.values()), report
        assert all(arm["history"]["trials"] for arm in arms.values()), report
        if case == "recovery":
            assert all(arm["resurrections"] for arm in arms.values()), report
            assert all(arm["recovery_seed"]["deaths"] == 1 for arm in arms.values()), report
            assert all(arm["recovery_seed"]["incoming_attackers"] for arm in arms.values()), report
        else:
            assert all(arm["incoming_attackers"] for arm in arms.values()), report
            assert all(bucket and bucket[0] == "contact" for bucket in first_buckets), report

    world(scenario, timeout=3600 if injured else 2400)
