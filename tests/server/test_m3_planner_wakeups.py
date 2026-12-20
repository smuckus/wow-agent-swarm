"""Drive replanning with live observations while a local skill remains in control."""

import asyncio
import json
import math

import pytest

from wowswarm.inference import ModelReply
from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    PlannerContext,
    PlannerWakeups,
    ReactionScheduler,
    Skill,
    SkillRef,
    SkillResult,
    StepCheck,
    WorkPlan,
    WorkPlanRunner,
    WorkPlanStore,
    WorkStep,
)

pytestmark = pytest.mark.server


def test_blocked_step_wakes_planner_and_live_burst_leaves_travel_running(
    world, tmp_path, eventually, saveall
):
    async def scenario(new_client):
        mover = await new_client()
        ally = await new_client()
        player, peer = PlayerAPI(mover), PlayerAPI(ally)
        character = player.snapshot()["character"]
        guid = character["guid"]
        store = WorkPlanStore(tmp_path / "plan.sqlite")
        store.install(
            guid,
            WorkPlan(
                "Meet an ally",
                (WorkStep("wait-for-invite", SkillRef("wait", "1"), "invitation"),),
            ),
        )
        revised = WorkPlan(
            "Wait at a new rendezvous",
            (WorkStep("walk-to-rendezvous", SkillRef("walk", "1"), "arrival"),),
        )
        planner_pending = asyncio.Event()
        release = asyncio.Event()
        replies = asyncio.Queue()
        calls = []
        burst_size = 8
        ally_guid = f"0x{ally.guid:016X}"

        class Backend:
            async def complete(self, messages, *, max_tokens=None):
                assert max_tokens == 350
                assert count_tokens(messages) <= 4000
                calls.append(messages)
                if len(calls) == 1:
                    planner_pending.set()
                    await release.wait()
                    return ModelReply("use the revised plan")
                return ModelReply("keep the revised plan")

        def count_tokens(messages):
            # The test backend uses one token per byte with fixed framing.
            return 32 + sum(len(message["content"].encode()) for message in messages)

        async def apply_reply(wakeup, reply):
            if reply.content == "use the revised plan":
                [cause] = wakeup.causes
                store.install(guid, revised, replace_after=cause.evidence["plan_version"])
            replies.put_nowait(wakeup)

        def invitation(snapshot, _step):
            assert snapshot["party"]["invitation"] is None
            return StepCheck("blocked", "no pending invitation")

        async def walk(context):
            move = await context.action("move_to", *context.inputs["destination"], pathfind=False)
            assert move["result"] == "arrived", move
            return SkillResult("done")

        wakeups = PlannerWakeups(
            Backend(),
            PlannerContext(player, store, count_tokens),
            apply_reply,
            player=player,
            observation_kinds=("chat",),
            relevant=lambda event: event.data.get("sender_guid") == ally_guid,
            coalesce_for=0.02,
            min_interval=0,
        )
        scheduler = ReactionScheduler(player, {"move_to": player.move_to}, wakeups=wakeups)
        runner = WorkPlanRunner(store, scheduler, {"invitation": invitation}, wakeups=wakeups)
        async with wakeups:
            blocked = await runner.advance()
            assert blocked.status == "needs_replan"
            async with asyncio.timeout(5):
                await planner_pending.wait()
            assert (await runner.advance()).version == blocked.version

            for index in range(burst_size):
                await peer.say(f"Rendezvous update {index}")
            assert await mover.wait_until(
                lambda: (
                    sum(record.get("cause") == "observation:chat" for record in wakeups.trace)
                    == burst_size
                )
            )

            start = character["position"]
            goal = (start["x"] + 5, start["y"] + 2, start["z"])
            assert await scheduler.run(
                Skill("walk-locally", walk), destination=goal
            ) == SkillResult("done")
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT position_x AS x, position_y AS y FROM characters WHERE guid = %s",
                mover.guid,
                check=lambda rows: (
                    bool(rows) and math.dist((rows[0]["x"], rows[0]["y"]), goal[:2]) < 0.75
                ),
                before=saveall,
            )
            assert len(calls) == 1 and replies.empty()
            assert store.load().plan != revised
            release.set()
            async with asyncio.timeout(5):
                first = await replies.get()
                coalesced = await replies.get()

        [cause] = first.causes
        assert first.count == 1 and cause.kind == "step_blocked"
        assert cause.reason == blocked.reason and cause.evidence["step_id"] == "wait-for-invite"
        assert cause.evidence["plan_version"] == blocked.version
        assert coalesced.count == burst_size + 1
        observation, finished = coalesced.causes
        assert observation.kind == "observation:chat" and finished.kind == "skill_finished"
        last_chat = player.events(("chat",))[-1]
        assert observation.evidence["event_sequence"] == last_chat["sequence"]
        assert observation.evidence["journal_id"] == last_chat["journal_id"]
        assert store.load().plan == revised
        assert len(calls) == 2
        initial, followup = (json.loads(messages[1]["content"]) for messages in calls)
        assert initial["goal"] == "Meet an ally"
        assert initial["plan"]["step"]["id"] == "wait-for-invite"
        assert initial["observations"]["self"]["health"] == character["health"]
        assert initial["wakeup"]["causes"][0]["reason"] == "no pending invitation"
        assert followup["goal"] == "Wait at a new rendezvous"
        assert followup["plan"]["step"]["id"] == "walk-to-rendezvous"
        chat = next(
            cause for cause in followup["wakeup"]["causes"] if cause["kind"] == "observation:chat"
        )
        assert chat["event"]["message"] == f"Rendezvous update {burst_size - 1}"
        assert chat["evidence"]["event_sequence"] == last_chat["sequence"]

    world(scenario)
