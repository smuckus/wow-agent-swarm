import asyncio

import pytest

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.runtime import Reaction, ReactionScheduler, Skill, SkillResult


class ObservedPlayer:
    def __init__(self):
        self.journal = Journal()
        self.can_travel = True

    def snapshot(self):
        return {
            "state_version": self.journal.state_version,
            "event_sequence": self.journal.sequence,
            "can_travel": self.can_travel,
        }

    def observe_events(self, kinds, *, max_pending):
        return ObservationStream(self.journal, kinds, after=None, max_pending=max_pending)


def always(_event, _snapshot):
    return True


def test_hostile_observation_preempts_and_cooldown_suppresses_a_repeat():
    async def scenario():
        player = ObservedPlayer()
        first_action = asyncio.Event()
        resumed_action = asyncio.Event()
        finished = asyncio.Event()
        stopped = asyncio.Event()
        release_stop = asyncio.Event()
        effects = []
        attempts = 0

        async def move():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_action.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()
                    await release_stop.wait()
                    effects.append("stop movement")
            else:
                resumed_action.set()
                await finished.wait()
            return {"result": "arrived"}

        async def respond():
            effects.append("defend")
            return {"result": "started"}

        async def travel(context):
            await context.action("move")
            return SkillResult("done")

        async def defend(context):
            with pytest.raises(RuntimeError, match="does not own"):
                await asyncio.create_task(context.action("respond"))
            await context.action("respond")
            return SkillResult("done")

        async def lower(_context):
            pytest.fail("the lower-priority reaction should be suppressed")

        scheduler = ReactionScheduler(
            player,
            {"move": move, "respond": respond},
            (
                Reaction(
                    "lower",
                    ("attacked",),
                    lambda event, _snapshot: event.sequence == 1,
                    Skill("lower", lower),
                ),
                Reaction(
                    "defend",
                    ("attacked",),
                    always,
                    Skill("defend", defend, revision="2"),
                    priority=10,
                    cooldown=60,
                ),
            ),
        )
        async with asyncio.TaskGroup() as tasks:
            run = tasks.create_task(
                scheduler.run(
                    Skill("travel", travel, interruptible=True, restart_on_interrupt=True)
                )
            )
            await first_action.wait()
            player.journal.record("attacked")
            await stopped.wait()
            assert effects == []
            release_stop.set()
            await resumed_action.wait()
            player.journal.record("attacked")
            while not any(record.get("reason") == "cooldown" for record in scheduler.trace):
                await asyncio.sleep(0)
            finished.set()
        assert run.result() == SkillResult("done")
        assert effects == ["stop movement", "defend"]
        assert any(
            record["kind"] == "skill_completed"
            and record["skill"] == "defend"
            and record["revision"] == "2"
            for record in scheduler.trace
        )
        assert any(
            record["kind"] == "reaction_suppressed"
            and record["reaction"] == "lower"
            and record["reason"] == "priority"
            for record in scheduler.trace
        )

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_resume_rechecks_preconditions():
    async def scenario():
        player = ObservedPlayer()
        traveling = asyncio.Event()
        starts = 0

        async def travel(_context):
            nonlocal starts
            starts += 1
            traveling.set()
            await asyncio.Future()

        async def defend(_context):
            player.can_travel = False
            return SkillResult("done")

        scheduler = ReactionScheduler(
            player, {}, (Reaction("defend", ("attacked",), always, Skill("defend", defend)),)
        )
        async with asyncio.TaskGroup() as tasks:
            run = tasks.create_task(
                scheduler.run(
                    Skill(
                        "travel",
                        travel,
                        precondition=lambda snapshot, _event: snapshot["can_travel"],
                        interruptible=True,
                        restart_on_interrupt=True,
                    )
                )
            )
            await traveling.wait()
            player.journal.record("attacked")
        assert run.result() == SkillResult("needs_replan", "cannot_resume")
        assert starts == 1
        assert scheduler.trace[-1]["reason"] == "precondition"

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


@pytest.mark.parametrize("safe_after_reaction", [False, True])
def test_failed_reaction_is_reported_separately_and_resume_uses_fresh_state(safe_after_reaction):
    async def scenario():
        player = ObservedPlayer()
        started = asyncio.Event()
        starts = 0

        async def travel(_context):
            nonlocal starts
            starts += 1
            if starts == 1:
                started.set()
                await asyncio.Future()
            return SkillResult("done", "arrived")

        async def defend(_context):
            player.can_travel = safe_after_reaction
            return SkillResult("needs_replan", "defense failed")

        scheduler = ReactionScheduler(player, {})
        reaction = Reaction("defend", ("attacked",), always, Skill("defend", defend))
        foreground = Skill(
            "travel",
            travel,
            interruptible=True,
            restart_on_interrupt=True,
            can_resume_after_reaction_failure=lambda snapshot: snapshot["can_travel"],
        )
        with scheduler.armed(reaction):
            run = asyncio.create_task(scheduler.run(foreground))
            await started.wait()
            player.journal.record("attacked")
            result = await run

        [outcome] = [row for row in scheduler.trace if row["kind"] == "reaction_finished"]
        assert (outcome["skill"], outcome["status"], outcome["reason"]) == (
            "defend",
            "needs_replan",
            "defense failed",
        )
        if safe_after_reaction:
            assert starts == 2 and result == SkillResult("done", "arrived")
        else:
            assert starts == 1 and result == SkillResult("needs_replan", "reaction_interrupted")

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_observation_gap_interrupts_foreground():
    async def scenario():
        player = ObservedPlayer()
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def travel(_context):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        scheduler = ReactionScheduler(
            player,
            {},
            (Reaction("unused", ("attacked",), lambda *_: False, Skill("unused", travel)),),
            max_pending=1,
        )
        async with asyncio.TaskGroup() as tasks:
            run = tasks.create_task(scheduler.run(Skill("travel", travel)))
            await started.wait()
            player.journal.record("attacked")
            player.journal.record("attacked")
        assert run.result() == SkillResult("needs_replan", "observation_gap")
        assert stopped.is_set()
        assert [record["kind"] for record in scheduler.trace] == [
            "skill_started",
            "observation_stale",
            "skill_interrupted",
        ]

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_temporary_reaction_uses_its_inputs_once_during_the_scoped_work():
    async def scenario():
        player = ObservedPlayer()
        started, resumed, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        responses = []
        attempts = 0

        async def travel(_context):
            nonlocal attempts
            attempts += 1
            (started if attempts == 1 else resumed).set()
            await finish.wait()
            return SkillResult("done")

        async def respond(context):
            responses.append((context.cause.kind, context.inputs["label"]))
            return SkillResult("done")

        scheduler = ReactionScheduler(player, {})
        scout = Skill("scout", travel, interruptible=True, restart_on_interrupt=True)
        watch = Reaction(
            "weather",
            ("weather_changed",),
            lambda event, _snapshot: event.data["weather"] == "rain",
            Skill("respond", respond),
            inputs={"label": "shelter"},
        )

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            with scheduler.armed(watch):
                task = tasks.create_task(scheduler.run(scout))
                await started.wait()
                player.journal.record("weather_changed", weather="clear")
                player.journal.record("weather_changed", weather="rain")
                await resumed.wait()
                player.journal.record("weather_changed", weather="rain")
                finish.set()
                assert (await task).status == "done"
        assert responses == [("weather_changed", "shelter")]
        selected = next(row for row in scheduler.trace if row["kind"] == "reaction_selected")
        interrupted = next(row for row in scheduler.trace if row["kind"] == "skill_interrupted")
        assert selected["cause_sequence"] == 2
        assert interrupted["by"] == selected["invocation"]

    asyncio.run(scenario())


def test_skill_stop_awaits_movement_cleanup_and_allows_a_later_attempt():
    from wowswarm.runtime.scheduler import SkillStop

    async def scenario():
        player = ObservedPlayer()
        moving = asyncio.Event()
        actions = []

        async def move():
            actions.append("move")
            if len(actions) == 1:
                moving.set()
                try:
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
                    actions.append("stopped")
            return {"result": "arrived"}

        async def search(context):
            await context.action("move")
            return SkillResult("done")

        scheduler = ReactionScheduler(
            player,
            {"move": move},
            stops={
                "search": SkillStop(
                    ("combat",),
                    lambda snapshot, event: not snapshot["can_travel"],
                    "combat",
                )
            },
        )
        skill = Skill("search", search, restart_on_interrupt=True)
        run = asyncio.create_task(scheduler.run(skill))
        await moving.wait()
        player.can_travel = False
        player.journal.record("combat")
        assert await run == SkillResult("needs_replan", "combat")
        assert actions == ["move", "stopped"]
        assert await scheduler.run(skill) == SkillResult("needs_replan", "combat")
        assert actions == ["move", "stopped"]
        player.can_travel = True
        assert await scheduler.run(skill) == SkillResult("done")
        assert actions == ["move", "stopped", "move"]

    asyncio.run(scenario())
