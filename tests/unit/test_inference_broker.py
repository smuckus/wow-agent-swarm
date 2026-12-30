"""End-to-end Unix socket requests with a deterministic substitute for Ollama."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from wowswarm.dashboard import shared_model
from wowswarm.evaluation.local_consultation import LocalConsultant
from wowswarm.inference.admission import ProcessSocialAdmission
from wowswarm.inference.backend import InferenceSettings
from wowswarm.inference.broker import MAX_BODY, Broker, address
from wowswarm.inference.ollama import TimedOllamaBackend


@asynccontextmanager
async def serving(path, handler, events):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        broker = Broker(client, path / "overlay/current.json", events.append)
        with address(path) as sock:
            server = await asyncio.start_unix_server(broker.accept, path=sock, limit=MAX_BODY)
        async with server:
            yield broker


async def eventually(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.001)


async def submit(path, agent, lane="social", phase="answer", timeout=5):
    gate = ProcessSocialAdmission(path, timeout=timeout)
    async with gate.lease(agent, planner=False, lane=lane) as slot:
        if lane == "consultation":

            async def consult():
                return await LocalConsultant._request(
                    None,
                    None,
                    dict(model="27b", stream=False, messages=[dict(role="user", content=agent)]),
                )

            return await slot.run(consult, activity=(agent, "27b", "Investigating", "Camp"))
        backend = TimedOllamaBackend(
            InferenceSettings(model="27b"), response_schema=None, record=lambda *a, **k: None
        )
        row = dict(phase=phase, peer="Abby", question="Where?", reply="Over here!")
        reply = await slot.run(
            lambda: backend.complete([dict(role="user", content=agent)]),
            activity=(agent, "27b", *shared_model.message(row)),
        )
        return reply.content


def test_twenty_contending_characters_share_one_rotation_across_both_lanes(tmp_path):
    async def run():
        go = asyncio.Event()
        events, calls = [], []

        async def ollama(request):
            payload = json.loads(request.content)
            calls.append(payload["messages"][0]["content"])
            await go.wait()
            return httpx.Response(200, json=dict(done=True, message=dict(content="ok")))

        async with serving(tmp_path, ollama, events):
            names = [f"Agent{i}" for i in range(20)]
            jobs = []
            for name in names:
                for lane in ("social", "consultation"):
                    jobs.append(asyncio.create_task(submit(tmp_path, name, lane)))
                    await eventually(
                        lambda: sum(e["event"] == "queued" for e in events) == len(jobs)
                    )
            assert calls == names[:1]
            go.set()
            results = await asyncio.gather(*jobs)
            assert calls == names * 2
            assert results[::2] == ["ok"] * 20
            assert all(r["message"]["content"] == "ok" for r in results[1::2])
            assert "Where?" not in json.dumps(events)
            assert [e["lane"] for e in events if e["event"] == "finish"] == ["social"] * 20 + [
                "consultation"
            ] * 20

    asyncio.run(run())


def test_withdrawals_and_disconnects_release_slot_and_overlay(tmp_path):
    async def run():
        events, calls = [], []
        path = tmp_path / "overlay/current.json"

        async def block(request):
            calls.append(json.loads(request.content)["messages"][0]["content"])
            await asyncio.Event().wait()

        async with serving(tmp_path, block, events) as broker:
            a = asyncio.create_task(submit(tmp_path, "Joe"))
            await eventually(lambda: len(calls) == 1)
            b = asyncio.create_task(submit(tmp_path, "Cancel"))
            await eventually(lambda: "Cancel" in broker.rotation.queues)
            c = asyncio.create_task(submit(tmp_path, "Jane", phase="interpret"))
            await eventually(lambda: "Jane" in broker.rotation.queues)
            b.cancel()
            await eventually(lambda: "Cancel" not in broker.rotation.queues)
            assert calls == ["Joe"]
            active = shared_model.current(path)
            assert active["name"] == "Joe" and active["task"] == "Answering Abby"
            assert active["detail"] == "Where?"
            a.cancel()
            await eventually(lambda: len(calls) == 2)
            assert calls == ["Joe", "Jane"]
            assert shared_model.current(path)["detail"] == "Over here!"
            c.cancel()
            await asyncio.gather(a, b, c, return_exceptions=True)
            await eventually(lambda: not broker.rotation.queues)
            assert not path.exists()
            path.write_text(json.dumps(active))
            assert shared_model.current(path) is None

    asyncio.run(run())


def test_failure_and_timeout_do_not_consume_next_turn(tmp_path):
    async def run():
        events = []

        async def ollama(request):
            name = json.loads(request.content)["messages"][0]["content"]
            if name == "slow":
                await asyncio.Event().wait()
            if name == "error":
                return httpx.Response(503)
            return httpx.Response(200, json=dict(done=True, message=dict(content="ok")))

        from wowswarm.inference.backend import InferenceUnavailable

        async with serving(tmp_path, ollama, events):
            for name in ("slow", "error"):
                with pytest.raises(InferenceUnavailable):
                    await submit(tmp_path, name, timeout=0.1)
            assert await submit(tmp_path, "next") == "ok"

    asyncio.run(run())
