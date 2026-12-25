"""A disposable pair witnesses the same retreat under a starter and a sandbox revision."""

import asyncio
import json
import time

import pytest

from wowswarm.evaluation.quest_skills import RADIUS, QuestSkills, active_attackers, combat_target
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime import ReactionScheduler, Skill, SkillLibrary, SkillRef
from wowswarm.runtime.hypothesis import (
    TRIAL_EVENT_KINDS,
    capture_sustained_escape,
    observe_trial,
)
from wowswarm.runtime.skill_workspace import SkillWorkspace

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_paired_same_name_retreat_revision_collects_comparable_live_evidence(
    world, query, eventually, settings, tmp_path
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    # A neutral wolf isolates the escape comparison from linked Defias pulls.
    start = navigator.nearest(0, (-8949.95, -132.49, 83.53), search=(8.0, 10.0, 8.0))
    assert start is not None
    skill = Skill("retreat", QuestSkills({}).retreat)
    library = SkillLibrary(tmp_path / "skills.sqlite", {"retreat": lambda _: skill})
    starter = SkillRef("retreat", "1")
    library.save(starter, "retreat", input_schema={})
    hypothesis = {
        "claim": "Leave combat alive and sustain clearance after retreating.",
        "evidence": {"kind": "sustained_escape"},
        "metric": "completion",
        "minimum_improvement": 1,
    }
    draft = {
        "name": "retreat",
        "description": "Use the existing retreat as an equal-behavior control.",
        "input_schema": {},
        "hypothesis": hypothesis,
        "body": [{"call": {"skill": "retreat", "inputs": {}}}],
    }
    workspace = SkillWorkspace(tmp_path / "skills.git", library)
    trial = workspace.prepare([draft], "retreat", "retreat-pair")
    library.publish_workspace(trial.programs, trial.entry, episode="retreat-pair")

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
        query(
            "characters",
            "UPDATE characters SET level=8, health=65535, power1=65535, map=0, "
            "position_x=%s, position_y=%s, position_z=%s, orientation=0 WHERE name=%s",
            *start,
            name,
        )

    async def scenario(new_client):
        pull_location = None
        target_guid = None

        async def run_arm(ref):
            nonlocal pull_location, target_guid
            client = await new_client(class_="mage", before_login=prepare)
            player = PlayerAPI(client)

            def snapshot():
                return player.snapshot(radius=RADIUS)

            def target():
                current = snapshot()
                if target_guid is not None:
                    unit = combat_target(current, target_guid)
                    if (
                        unit
                        and not unit["in_combat"]
                        and unit["health"] == unit["max_health"]
                        and 12 < unit["distance"] < 30
                    ):
                        return unit
                    return None
                return min(
                    (
                        unit
                        for unit in current["nearby"]
                        if unit.get("entry") == 299
                        and unit.get("health", 0) > 30
                        and unit.get("distance", 0) > 15
                        and not unit.get("in_combat")
                    ),
                    key=lambda unit: unit["distance"],
                    default=None,
                )

            try:
                if pull_location is None:
                    for _ in range(3):
                        assert await client.wait_until(target)
                        unit = target()
                        assert unit is not None
                        if unit["distance"] < 30:
                            target_guid = unit["guid"]
                            position = snapshot()["character"]["position"]
                            pull_location = tuple(position[axis] for axis in "xyz")
                            break
                        position = unit["position"]
                        result = await player.move_to(
                            *(position[axis] for axis in "xyz"),
                            max_yards=unit["distance"] - 23,
                        )
                        assert result["result"] in {"arrived", "partial"}, result
                    assert pull_location is not None
                else:
                    result = await player.move_to(*pull_location)
                    assert result["result"] == "arrived", result

                assert await client.wait_until(target, timeout=45)
                assert not snapshot()["character"]["in_combat"]
                # A leashing mob can report full health while evading, and Fireball can miss.
                for _ in range(3):
                    assert (await player.face(target_guid))["result"] == "sent"
                    await asyncio.sleep(0.3)
                    result = await player.cast(133, target_guid)
                    if result.get("reason") == "unit_not_infront":
                        continue
                    assert result["result"] in {"started", "launched"}, result
                    if await client.wait_until(
                        lambda: any(
                            unit["guid"] == target_guid for unit in active_attackers(snapshot())
                        ),
                        timeout=5,
                    ):
                        break
                else:
                    pytest.fail("Fireball did not establish contact with the matched creature")
                before = snapshot()
                scheduler = ReactionScheduler(
                    player,
                    {"stop_attack": player.stop_attack, "move_to": player.move_to},
                    library=library,
                )
                started = time.monotonic()
                retreat = await scheduler.run(ref)
                elapsed = time.monotonic() - started
                after = snapshot()
                escape = await capture_sustained_escape(player, before, after)
                events = player.events(TRIAL_EVENT_KINDS, after=before["event_sequence"])
                return observe_trial(
                    before,
                    after,
                    {},
                    events,
                    elapsed,
                    combat_target,
                    status=retreat.status,
                    escape=escape,
                )
            finally:
                await client.close()

        baseline = await run_arm(starter)
        library.record_observation(starter, "paired-starter", {}, baseline)
        candidate = await run_arm(trial.entry)
        assessment = library.compare_trial(trial.entry, hypothesis, {}, candidate)
        report = {"starter": baseline, "candidate": candidate, "assessment": assessment}
        (tmp_path / "retreat-pair.json").write_text(json.dumps(report, indent=2))
        assert assessment["starter_attempt"] == "paired-starter", report
        assert assessment["candidate_evidence"]["clear_seconds"] >= 5, report
        assert assessment["starter_evidence"]["clear_seconds"] >= 5, report
        assert assessment["verdict"] == "not_improved", report
        assert (
            library.assess_trial(
                trial.entry, "paired-candidate", died=False, proof=None, assessment=assessment
            )
            == "rejected"
        )

    world(scenario, timeout=180)
