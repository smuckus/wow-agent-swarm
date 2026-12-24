import asyncio
from contextlib import suppress

import pytest

from wowswarm.inference import InferenceError, InferenceUnavailable, ModelReply, ParallelBackend
from wowswarm.inference.admission import AdmissionQueueFull, InferenceAdmission, InferenceDeadline


def test_admission_prefers_planners_and_cancellation_returns_the_slot():
    async def scenario():
        pool = InferenceAdmission(slots=2, agents=3)
        started = asyncio.Queue()
        work = {name: asyncio.Event() for name in ("study", "first", "second", "later")}

        async def request(name, planner):
            async def backend():
                started.put_nowait(name)
                await work[name].wait()

            async with pool.lease(name, planner=planner) as slot:
                await slot.run(backend)

        study = asyncio.create_task(request("study", False))
        assert await started.get() == "study"
        first = asyncio.create_task(request("first", True))
        assert await started.get() == "first"
        later = asyncio.create_task(request("later", False))
        second = asyncio.create_task(request("second", True))
        await asyncio.sleep(0)
        first.cancel()
        with suppress(asyncio.CancelledError):
            await first
        assert await started.get() == "second"
        assert pool.snapshot() == {
            "planner_active": 1,
            "background_active": 1,
            "planner_queued": 0,
            "background_queued": 1,
        }
        work["study"].set()
        assert await started.get() == "later"
        work["second"].set()
        work["later"].set()
        await asyncio.gather(study, second, later)
        assert not any(pool.snapshot().values())

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_admitted_deadlines_free_both_busy_slots():
    async def scenario():
        started = asyncio.Queue()
        pool = InferenceAdmission(
            slots=2,
            planner_slots=1,
            planner_timeout=0.08,
            background_timeout=0.16,
        )

        async def request(name, planner, slow):
            async with pool.lease(name, planner=planner) as slot:

                async def query():
                    started.put_nowait(name)
                    if slow:
                        await asyncio.Future()
                    return "finished"

                return await slot.run(query)

        first = asyncio.create_task(request("slow planner", True, True))
        second = asyncio.create_task(request("slow learner", False, True))
        assert {await started.get(), await started.get()} == {"slow planner", "slow learner"}
        upcoming = asyncio.create_task(request("next planner", True, False))
        with pytest.raises(InferenceDeadline):
            await first
        assert await upcoming == "finished"
        with pytest.raises(InferenceDeadline):
            await second
        assert not any(pool.snapshot().values())

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_shared_backend_bounds_the_queue_and_keeps_cancelled_http_slots():
    async def scenario():
        requests = asyncio.Queue()
        release = asyncio.Event()

        class Backend:
            async def complete(self, messages, *, max_tokens=None):
                requests.put_nowait((messages, max_tokens))
                await release.wait()
                return ModelReply("done")

        pool = ParallelBackend(Backend(), max_in_flight=1, max_queued=1)
        active = asyncio.create_task(pool.complete([{"content": "first"}], max_tokens=350))
        assert await requests.get() == ([{"content": "first"}], 350)
        waiting = asyncio.create_task(pool.complete([{"content": "queued"}]))
        await asyncio.sleep(0)
        assert pool.in_flight == 1 and pool.queued == 1
        with pytest.raises(InferenceUnavailable, match="queue is full"):
            await pool.complete([])

        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert pool.in_flight == 1 and pool.queued == 1
        assert requests.empty()

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert pool.in_flight == 1 and pool.queued == 0

        release.set()
        assert await pool.complete([]) == ModelReply("done")
        assert pool.in_flight == pool.queued == 0

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_shared_backend_admits_five_agents_and_releases_failed_calls():
    async def scenario():
        starting = asyncio.Queue()
        release = asyncio.Event()

        class Backend:
            async def complete(self, messages):
                starting.put_nowait(messages[0]["id"])
                await release.wait()
                if messages[0]["id"] == 0:
                    raise InferenceError("test failure")
                return ModelReply("done")

        pool = ParallelBackend(Backend())
        jobs = [asyncio.create_task(pool.complete([{"id": index}])) for index in range(5)]
        assert {await starting.get() for _ in range(5)} == set(range(5))
        assert pool.in_flight == 5 and pool.queued == 0
        release.set()
        first, *others = await asyncio.gather(*jobs, return_exceptions=True)
        assert isinstance(first, InferenceError)
        assert others == [ModelReply("done")] * 4
        assert pool.in_flight == pool.queued == 0

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_map_and_learning_requests_from_one_agent_can_wait_independently():
    async def scenario():
        pool = InferenceAdmission(slots=2, agents=2, planner_slots=1)
        admitted = []

        async def request(lane):
            async with pool.lease("agent", planner=False, lane=lane):
                admitted.append(lane)

        async with pool.lease("other", planner=False):
            map_search = asyncio.create_task(request("map_search"))
            learner = asyncio.create_task(request("learning"))
            await asyncio.sleep(0)
            assert pool.snapshot()["background_queued"] == 2
            with pytest.raises(AdmissionQueueFull, match="already has a request"):
                await request("map_search")
            async with pool.lease("agent", planner=True):
                assert pool.snapshot()["planner_active"] == 1
                assert pool.snapshot()["background_active"] == 1
        await asyncio.gather(map_search, learner)
        assert admitted == ["map_search", "learning"]
        assert not any(pool.snapshot().values())

    asyncio.run(asyncio.wait_for(scenario(), 2))
