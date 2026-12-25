"""Collect live personal encounter histories and evaluate their use on unseen starts."""

import asyncio
import json
import math
import os
import time
from pathlib import Path

import pytest

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.evaluation.quest_skills import RADIUS, active_attackers, coordinates
from wowswarm.evaluation.scenario_skills import ScenarioSkills
from wowswarm.inference import ModelReply
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime import Skill

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

_TRAINING_POSITION = (-9079.0, -201.0, 72.0)
_TRAINING_ENTRY = 38  # Defias Thug in Northshire.
_HELD_OUT_ENTRY = 3101  # Outdoor Vile Familiars in the Valley of Trials.


def _nearest_creature(snapshot, entry):
    return min(
        (
            unit
            for unit in snapshot["nearby"]
            if unit.get("entry") == entry and unit.get("alive") and not unit.get("in_combat")
        ),
        key=lambda unit: unit["distance"],
        default=None,
    )


def _ground_near(navigation, map_id, x, y, z):
    return navigation.nearest(map_id, (x, y, z), search=(8.0, 10.0, 12.0))


def _held_out_start(query, navigation, case):
    spawns = query(
        "mangos",
        "SELECT guid, position_x AS x, position_y AS y, position_z AS z FROM creature "
        "WHERE map=1 AND id=%s AND position_x < -160 ORDER BY position_x",
        _HELD_OUT_ENTRY,
    )
    for spawn in spawns:
        pack = sum(
            math.dist(coordinates(spawn), coordinates(other)) < 16
            for other in spawns
            if other["guid"] != spawn["guid"]
        )
        if (case == "isolated") == bool(pack):
            continue
        for dx, dy in ((-29, 0), (0, -29), (0, 29), (29, 0)):
            ground = _ground_near(navigation, 1, spawn["x"] + dx, spawn["y"] + dy, spawn["z"])
            if (
                ground
                and 24 <= math.dist(ground, coordinates(spawn)) <= 34
                and all(math.dist(ground, coordinates(other)) > 23 for other in spawns)
            ):
                return ground, spawn["guid"]
    pytest.fail(f"no walkable {case} start at a Vile Familiar spawn")


def _projected_outcome(player, start, cursor):
    after = player.snapshot(radius=RADIUS)["character"]
    events = player.events(
        ("attack_started", "melee", "spell_damage", "unit_changed", "xp_gained", "resurrected"),
        after=cursor,
    )
    guid = after["guid"]
    attacks = [
        event
        for event in events
        if event["kind"] in {"attack_started", "melee", "spell_damage"}
        and event.get("target") == guid
        and event.get("attacker") != guid
    ]
    attackers = list(dict.fromkeys(event["attacker"] for event in attacks))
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
        "incoming_attackers": attackers,
        "additional_attackers": max(0, len(attackers) - 1),
        "xp": sum(event.get("total_exp", 0) for event in events if event["kind"] == "xp_gained"),
        "resurrections": [event for event in events if event["kind"] == "resurrected"],
        "first_attack_sequence": attacks[0]["sequence"] if attacks else None,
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


async def _collect_personal_history(baseline, client, origin, tactics):
    """Assign tactics in turn during training and let live receipts determine the outcomes."""
    player = baseline.player
    encounters = baseline.encounters
    survival = baseline.survival
    measurements = []

    def snapshot():
        return player.snapshot(radius=RADIUS)

    async with encounters.watch(player, snapshot=snapshot):
        for assigned in tactics:
            if not snapshot()["character"]["alive"]:
                recovery = ScenarioSkills({}, player, (), None)
                result = await baseline.scheduler.run(
                    Skill("recover_corpse", recovery.recover_corpse)
                )
                if result.status != "done":
                    break
            if snapshot()["character"]["in_combat"]:
                await baseline.scheduler.run(baseline.library.starter_card("retreat").ref)
                if snapshot()["character"]["in_combat"]:
                    break
            movement = await player.move_to(*origin)
            if movement["result"] != "arrived":
                break
            origin_state = snapshot()
            survival.remember(origin_state)
            character = origin_state["character"]
            if character["health"] < 0.8 * character["max_health"]:
                await baseline.scheduler.run(baseline.library.starter_card("rest").ref)
            origin_state = snapshot()
            unit = _nearest_creature(origin_state, _TRAINING_ENTRY)
            if unit is None:
                continue
            cursor = origin_state["event_sequence"]
            route = [
                coordinates(origin_state["character"]["position"]),
                coordinates(unit["position"]),
            ]
            encounters.choose(
                survival._context(origin_state, "approach", [unit]),
                "proceed",
                target=unit["guid"],
                route=route,
            )
            movement = await player.move_to(*route[-1], max_yards=max(1, unit["distance"] - 3))
            if movement["result"] not in {"arrived", "partial"}:
                continue
            if not active_attackers(snapshot()):
                await player.face(unit["guid"])
                await asyncio.sleep(0.3)
                await player.attack(unit["guid"])
            if not await client.wait_until(lambda: bool(active_attackers(snapshot())), timeout=8):
                continue
            opening = snapshot()
            character = opening["character"]
            attackers = active_attackers(opening)
            target = min(attackers, key=lambda row: row["distance"])
            context = survival._context(opening, "contact", attackers)
            encounters.observe(opening)
            encounters.choose(context, assigned, target=target["guid"])
            ref = baseline.library.starter_card(assigned).ref
            args = {"target": target["guid"]} if assigned == "fight" else {}
            result = await baseline.scheduler.run(ref, **args)
            # Allow genuine clearance, but cap time spent waiting for censored follow-up.
            await client.wait_until(lambda: not snapshot()["character"]["in_combat"], timeout=4)
            measurements.append(
                {
                    "tactic": assigned,
                    "result": result.status,
                    **_projected_outcome(player, character, cursor),
                }
            )
            if snapshot()["character"]["alive"] and not snapshot()["character"]["in_combat"]:
                await asyncio.sleep(encounters.clearance_seconds + 1)
                encounters.observe(snapshot())
    return {"trials": measurements, "summary": encounters.summary()}


@pytest.mark.parametrize("case", ("isolated", "pack", "recovery"))
def test_encounter_history_transfer_on_disposable_pairs(
    case, world, query, eventually, settings, tmp_path
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    training = _ground_near(navigator, 0, *_TRAINING_POSITION)
    assert training is not None
    held_out, target_spawn = _held_out_start(query, navigator, case)
    repetitions = int(os.getenv("WOWSWARM_ENCOUNTER_TRAINING_REPETITIONS", "4"))
    assert 1 <= repetitions <= 8
    tactics = ("fight", "retreat") * repetitions

    def place(name, map_id, position, *, level=None, health=65535):
        eventually(
            "characters",
            "SELECT guid, online FROM characters WHERE name=%s",
            name,
            check=lambda rows: bool(rows) and rows[0]["online"] == 0,
        )
        if level is not None:
            query("characters", "UPDATE characters SET level=%s WHERE name=%s", level, name)
        query(
            "characters",
            "UPDATE characters SET health=%s, map=%s, "
            "position_x=%s, position_y=%s, position_z=%s, orientation=0 WHERE name=%s",
            health,
            map_id,
            *position,
            name,
        )

    async def scenario(new_client):
        async def arm(use_experience):
            label = "experienced" if use_experience else "experience_off"
            path = tmp_path / label
            client = await new_client(
                # Training is in Northshire. Alliance guards must not become hostile.
                race="human",
                class_="warrior",
                before_login=lambda name: place(name, 0, training, level=4),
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
                )
                history = await _collect_personal_history(opening, client, training, tactics)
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
                        and int(row["guid"], 16) & 0xFFFFFF == target_spawn
                        and not row.get("in_combat")
                    ),
                    None,
                )

            task = None
            try:
                assert not client.dead, "Training character died before the held-out start"
                # A prior paired kill may have started the creature's respawn timer.
                assert await client.wait_until(target, timeout=350)
                selected = target()
                assert selected is not None
                if case == "recovery":
                    await player.move_to(*coordinates(selected["position"]))
                    if not client.dead:
                        await player.attack(selected["guid"])
                    assert await client.wait_until(lambda: client.dead, timeout=50)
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
                    use_experience=use_experience,
                    learn_encounters=False,
                    death_budget=3,
                )
                baseline.survival.remember(beginning)
                started = time.monotonic()
                task = asyncio.create_task(baseline.run(max_decisions=10))
                if case == "recovery":
                    # The recovery control runs before the strategic call.
                    await asyncio.wait_for(planner.started.wait(), timeout=120)
                else:
                    await asyncio.wait_for(planner.started.wait(), timeout=10)
                    movement = await player.move_to(
                        *coordinates(selected["position"]),
                        max_yards=max(1, selected["distance"] - 2),
                    )
                    assert movement["result"] in {"arrived", "partial", "interrupted"}, movement
                    if not active_attackers(snapshot()) and not client.dead:
                        await player.face(selected["guid"])
                        await asyncio.sleep(0.3)
                        await player.attack(selected["guid"])
                    acted = await client.wait_until(
                        lambda: _control(path).get("metrics", {}).get("local_actions", 0) > 0,
                        timeout=12,
                    )
                    assert acted, player.events(after=beginning["event_sequence"])
                planner.release.set()
                await asyncio.wait_for(task, timeout=80)
                return {
                    "history": history,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "encounters": baseline.encounters.summary(),
                    "control": _control(path),
                    "opening_equipment": [
                        [item["entry"], item.get("broken", False)] if item else None
                        for item in beginning.get("equipment", ())
                    ],
                    **_projected_outcome(
                        player, beginning["character"], beginning["event_sequence"]
                    ),
                }
            finally:
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await client.close()

        order = (True, False) if case == "pack" else (False, True)
        arms = {}
        for experienced in order:
            arms[experienced] = await arm(experienced)
        control, experienced = arms[False], arms[True]
        decision_changed = experienced["encounters"]["changed_tactics"] > 0
        paired_delta = {
            name: experienced[name] - control[name]
            for name in ("deaths", "additional_attackers", "xp", "elapsed_seconds")
        }
        opening, comparison = control["before"], experienced["before"]
        matched_start = (
            all(opening[key] == comparison[key] for key in ("map_id", "level", "health", "alive"))
            and control["opening_equipment"] == experienced["opening_equipment"]
            and math.dist(coordinates(opening["position"]), coordinates(comparison["position"]))
            <= 6
        )
        made_progress = (
            experienced["after"]["alive"] and bool(experienced["resurrections"])
            if case == "recovery"
            else experienced["xp"] > 0
        )
        improved = (
            matched_start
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
            "order_experience_enabled": order,
            "control": control,
            "experienced": experienced,
            "paired_delta": paired_delta,
            "matched_start": matched_start,
            "decision_changed": decision_changed,
            "improved": improved,
            "transfer_observed": decision_changed and improved,
        }
        (tmp_path / "held-out-encounter-pair.json").write_text(json.dumps(report, indent=2))
        assert control["encounters"]["use_experience"] is False
        assert experienced["encounters"]["use_experience"] is True
        assert all(not arm["encounters"]["learn"] for arm in arms.values())
        assert control["before"]["guid"] != experienced["before"]["guid"]
        assert all(arm["history"]["summary"]["contexts"] for arm in arms.values()), report
        assert all(arm["history"]["trials"] for arm in arms.values()), report
        if case == "recovery":
            assert all(arm["resurrections"] for arm in arms.values()), report
        else:
            assert all(arm["incoming_attackers"] for arm in arms.values()), report
            assert all(
                arm["encounters"]["last_comparison"] is not None
                and arm["encounters"]["last_comparison"]["context"]["phase"] == "contact"
                for arm in arms.values()
            ), report

    world(scenario, timeout=1200)
