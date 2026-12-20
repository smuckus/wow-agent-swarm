"""Verify saved skill revisions and local child interruption on the live server."""

import asyncio
import math

import pytest

from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    ReactionScheduler,
    Skill,
    SkillLibrary,
    SkillMetrics,
    SkillRef,
    SkillResult,
)

pytestmark = pytest.mark.server


def test_saved_travel_skill_composes_and_stops_on_a_live_invite(
    world, tmp_path, settings, eventually, saveall
):
    async def scenario(new_client):
        mover = await new_client()
        ally = await new_client()
        player = PlayerAPI(mover)
        peer = PlayerAPI(ally)

        async def walk(context):
            await context.action("say", context.inputs["announcement"])
            result = await context.action(
                "move_to", *context.inputs["destination"], max_yards=context.inputs.get("max_yards")
            )
            return SkillResult(
                "done" if result["result"] == "arrived" else "needs_replan",
                result.get("reason"),
            )

        def bind_walk(_inputs):
            return Skill(
                "walk",
                walk,
                precondition=lambda snapshot, _cause: snapshot["party"]["invitation"] is None,
                recheck_on=("party_invite",),
            )

        async def deliver(context):
            result = await context.call(
                context.inputs["travel"], destination=context.inputs["goal"]
            )
            if result.reason == "precondition_invalidated":
                await context.action("say", "Delivery paused")
                await context.action("decline_invite")
                return SkillResult("done")
            return result

        async def survey(context):
            assert context.can_call(context.inputs["travel"], destination=context.inputs["goal"])
            result = await context.call(
                context.inputs["travel"], destination=context.inputs["goal"]
            )
            if result.status == "done":
                await context.action("say", "Survey complete")
            return result

        original, revised = SkillRef("travel", "1"), SkillRef("travel", "2")
        implementations = {"walk-v1": bind_walk}
        path = tmp_path / "skills.sqlite"
        library = SkillLibrary(path, implementations)
        library.save(
            original,
            "walk-v1",
            defaults={"announcement": "Starting walk"},
            expected_effects=("Announce departure", "Reach the destination"),
        )
        library.save(
            revised,
            "walk-v1",
            defaults={"announcement": "Starting revised walk"},
            expected_effects=("Announce the revised walk", "Reach the destination"),
        )
        scheduler = ReactionScheduler(
            player,
            {"say": player.say, "move_to": player.move_to, "decline_invite": player.decline_invite},
            library=SkillLibrary(path, implementations),
        )
        delivery, surveying = Skill("delivery", deliver), Skill("survey", survey)
        start = player.snapshot()["character"]["position"]
        home = (start["x"], start["y"], start["z"])
        navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
        near = await navigator.anearest(0, (home[0] + 5, home[1] + 2, home[2]))
        assert near is not None
        for revision, announcement in (
            (original, "Starting walk"),
            (revised, "Starting revised walk"),
        ):
            cursor = peer.snapshot()["event_sequence"]
            assert await scheduler.run(delivery, travel=revision, goal=near) == SkillResult("done")
            assert await scheduler.run(surveying, travel=revision, goal=home) == SkillResult("done")
            assert await ally.wait_until(
                lambda announcement=announcement, cursor=cursor: (
                    sum(
                        entry["message"] == announcement
                        for entry in peer.events(("chat",), after=cursor)
                        if entry["sender_guid"] == f"0x{mover.guid:016X}"
                    )
                    == 2
                )
            )

        assert await scheduler.run(original, destination=near, max_yards=0) == SkillResult(
            "needs_replan", "invalid_max_yards"
        )

        goal = (-8985.33, -149.461, 82.0318)
        cursor = player.snapshot()["event_sequence"]
        async with (
            player.observe_events(("move_started",), after=cursor) as movement,
            asyncio.TaskGroup() as tasks,
        ):
            running = tasks.create_task(scheduler.run(delivery, travel=revised, goal=goal))
            async with asyncio.timeout(10):
                await anext(movement)
            invitation = await peer.invite(mover.guid)
            assert invitation["result"] == "invited", invitation
        assert running.result() == SkillResult("done")
        assert await ally.wait_until(
            lambda: any(event["message"] == "Delivery paused" for event in peer.events(("chat",)))
        )
        [cancelled] = player.events(("move_cancelled",), after=cursor)
        stopped = cancelled["position"]
        assert math.hypot(stopped["x"] - goal[0], stopped["y"] - goal[1]) > 10
        assert player.snapshot()["party"]["invitation"] is None
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT position_x AS x, position_y AS y FROM characters WHERE guid = %s",
            mover.guid,
            check=lambda rows: (
                bool(rows)
                and math.hypot(rows[0]["x"] - stopped["x"], rows[0]["y"] - stopped["y"]) < 1
            ),
            before=saveall,
        )
        trace = scheduler.trace
        [interrupted] = [
            entry
            for entry in trace
            if entry["skill"] == "travel" and entry["kind"] == "skill_interrupted"
        ]
        [invite] = player.events(("party_invite",), after=cursor)
        assert interrupted["revision"] == revised.revision
        assert interrupted["trigger_sequence"] == invite["sequence"]
        assert any(
            entry["kind"] == "skill_completed"
            and entry["skill"] == "delivery"
            and entry["invocation"] == interrupted["parent_invocation"]
            and entry["sequence"] > interrupted["sequence"]
            for entry in trace
        )
        reopened = SkillLibrary(path, implementations={})
        assert reopened.describe(original).expected_effects == (
            "Announce departure",
            "Reach the destination",
        )
        assert reopened.describe(revised).expected_effects == (
            "Announce the revised walk",
            "Reach the destination",
        )
        assert reopened.metrics(original) == SkillMetrics(successes=2, failures=1)
        assert reopened.metrics(revised) == SkillMetrics(successes=2, interruptions=1)
        [failure] = [row for row in reopened.history(original) if row.outcome == "failure"]
        assert failure.reason == "invalid_max_yards"
        [stopped_attempt] = [
            row for row in reopened.history(revised) if row.outcome == "interrupted"
        ]
        assert stopped_attempt.reason == "precondition_invalidated"
        assert stopped_attempt.attempt_id == interrupted["attempt_id"]

    world(scenario)
