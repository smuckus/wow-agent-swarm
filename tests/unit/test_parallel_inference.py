import asyncio

import pytest

from wowswarm.inference import InferenceError, InferenceUnavailable, ModelReply, ParallelBackend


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
