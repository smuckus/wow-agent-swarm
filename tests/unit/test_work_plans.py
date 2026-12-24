import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from wowswarm.runtime import (
    PlanBusyError,
    SkillRef,
    SkillResult,
    StepCheck,
    WorkPlan,
    WorkPlanRunner,
    WorkPlanStore,
    WorkStep,
)

CHARACTER = "0x0000000000000001"
CLAIM = SkillRef("claim", "2")


class ObservedScheduler:
    def __init__(self, journal_id):
        self.journal_id = journal_id
        self.observations = 0
        self.calls = []

    async def refresh_snapshot(self):
        self.observations += 1
        return {
            "character": {"guid": CHARACTER},
            "journal_id": self.journal_id,
            "event_sequence": self.observations,
            "state_version": self.observations,
        }

    async def run(self, skill, **inputs):
        self.calls.append((skill, inputs))
        return SkillResult("needs_replan", "server_rejected")


def ready(_snapshot, _step):
    return StepCheck("ready", "the action remains available")


def test_waiting_reward_selection_survives_checkpoint_without_retry(tmp_path):
    async def scenario():
        class RewardScheduler(ObservedScheduler):
            async def run(self, skill, **inputs):
                self.calls.append((skill, inputs))
                return SkillResult("waiting_for_reward_selection", "Select a reward.")

        path = tmp_path / "plan.sqlite"
        store = WorkPlanStore(path)
        store.install(
            CHARACTER,
            WorkPlan("Claim reward", (WorkStep("offer", CLAIM, "offer", max_attempts=1),)),
        )
        scheduler = RewardScheduler("before")
        state = await WorkPlanRunner(store, scheduler, {"offer": ready}).advance()
        assert state.status == "waiting_for_reward_selection"
        assert not state.outcome_unknown and state.attempts == 1
        assert len(scheduler.calls) == 1

        restarted = WorkPlanStore(path)
        scheduler = RewardScheduler("after")
        state = await WorkPlanRunner(restarted, scheduler, {"offer": ready}).advance()
        assert state.status == "waiting_for_reward_selection"
        assert state.reason == "Select a reward."
        assert scheduler.calls == []

    asyncio.run(scenario())


async def crash_in_dispatch(path):
    class CrashingScheduler(ObservedScheduler):
        async def run(self, skill, **inputs):
            os._exit(27)

    store = WorkPlanStore(path)
    store.install(
        CHARACTER,
        WorkPlan(
            "Claim an observed reward",
            (
                WorkStep("arrive", CLAIM, "arrived"),
                WorkStep(
                    "claim",
                    CLAIM,
                    "claimable",
                    {"helpers": [SkillRef("open", "5"), ["skill_ref", "as", "data"]]},
                ),
            ),
        ),
    )
    runner = WorkPlanRunner(
        store,
        CrashingScheduler("old-journal"),
        {"arrived": lambda *_: StepCheck("satisfied", "already there"), "claimable": ready},
    )
    await runner.advance()
    await runner.advance()


@pytest.mark.parametrize("resolution", ["satisfied", "abandon"])
def test_process_exit_leaves_unknown_step_until_fresh_evidence_resolves_it(tmp_path, resolution):
    path = tmp_path / "plan.sqlite"
    crash = subprocess.run([sys.executable, __file__, str(path)], check=False, timeout=10)
    assert crash.returncode == 27

    async def scenario():
        store = WorkPlanStore(path)
        pending = store.load()
        assert pending.current_step.id == "claim"
        assert pending.current_step.inputs["helpers"] == [
            SkillRef("open", "5"),
            ["skill_ref", "as", "data"],
        ]
        assert pending.evidence.step_id == "claim"
        assert pending.evidence.journal_id == "old-journal"
        assert pending.attempts == 1 and pending.outcome_unknown

        class ReconnectedScheduler(ObservedScheduler):
            available = False

            async def refresh_snapshot(self):
                if not self.available:
                    raise TimeoutError
                return await super().refresh_snapshot()

        scheduler = ReconnectedScheduler("new-journal")
        observed = "unknown"

        def check(snapshot, _step):
            assert snapshot["journal_id"] == "new-journal"
            return StepCheck(observed, "current world observation")

        runner = WorkPlanRunner(store, scheduler, {"claimable": check})
        paused = await runner.advance()
        assert paused.status == "progress" and paused.reason == "observation_unavailable"
        assert paused.outcome_unknown and scheduler.calls == []
        with pytest.raises(ValueError, match="reconciled"):
            store.install(CHARACTER, pending.plan, replace_after=paused.version)

        scheduler.available = True
        unresolved = await runner.advance()
        assert unresolved.status == "needs_replan"
        assert unresolved.outcome_unknown and scheduler.calls == []
        assert unresolved.evidence.journal_id == "new-journal"
        observed = resolution
        done = await runner.advance()
        assert done.status == ("done" if resolution == "satisfied" else "needs_replan")
        assert not done.outcome_unknown
        assert scheduler.calls == []
        assert done.evidence.event_sequence == 2
        if resolution == "abandon":
            replacement = store.install(CHARACTER, pending.plan, replace_after=done.version)
            assert replacement.attempts == 0 and not replacement.outcome_unknown

    asyncio.run(scenario())


def test_claim_blocks_concurrent_dispatch_and_attempt_limit_survives_restart(tmp_path):
    async def scenario():
        running = asyncio.Event()
        release = asyncio.Event()

        class WaitingScheduler(ObservedScheduler):
            async def run(self, skill, **inputs):
                running.set()
                await release.wait()
                return await super().run(skill, **inputs)

        path = tmp_path / "plan.sqlite"
        store = WorkPlanStore(path)
        store.install(
            CHARACTER, WorkPlan("Claim", (WorkStep("claim", CLAIM, "ready", max_attempts=1),))
        )
        scheduler = WaitingScheduler("first")
        other = ObservedScheduler("second")
        competing_store = WorkPlanStore(path)
        competing_runner = WorkPlanRunner(competing_store, other, {"ready": ready})
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(WorkPlanRunner(store, scheduler, {"ready": ready}).advance())
            await running.wait()
            with pytest.raises(PlanBusyError):
                await competing_runner.advance()
            assert competing_store.load().outcome_unknown
            release.set()

        assert task.result().reason == "attempt_limit"
        assert not task.result().outcome_unknown
        assert scheduler.calls == [(CLAIM, {})]
        final = await competing_runner.advance()
        assert final.status == "needs_replan" and final.reason == "attempt_limit"
        assert final.attempts == 1 and other.calls == []

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


if __name__ == "__main__":
    asyncio.run(crash_in_dispatch(Path(sys.argv[1])))
