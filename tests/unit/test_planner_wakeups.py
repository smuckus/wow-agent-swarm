import asyncio

from wowswarm.inference import InferenceUnavailable, ModelReply
from wowswarm.inference.admission import InferenceAdmission
from wowswarm.runtime import AgentTelemetry, PlannerWakeups, WakeupCause


def test_waiting_for_admission_keeps_coalescing_and_builds_from_fresh_state():
    async def scenario():
        pool = InferenceAdmission(slots=1)
        delivered = asyncio.Queue()
        observed = {"sequence": 1}

        class Backend:
            async def complete(self, messages):
                assert messages[0]["content"] == "9"
                return ModelReply("reply")

        async def on_reply(wakeup, reply):
            delivered.put_nowait(wakeup)

        planner = PlannerWakeups(
            Backend(),
            lambda _: [{"content": str(observed["sequence"])}],
            on_reply,
            coalesce_for=0,
            min_interval=0,
            admission=pool,
            agent="agent",
        )
        async with planner:
            async with pool.lease("first", planner=True):
                planner.request(WakeupCause("step_ready"))
                await asyncio.sleep(0)
                assert pool.snapshot()["planner_queued"] == 1
                observed["sequence"] = 9
                planner.request(WakeupCause("observation:appeared"))
                assert delivered.empty()
            wakeup = await delivered.get()
        assert [cause.kind for cause in wakeup.causes] == ["step_ready", "observation:appeared"]

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_planner_coalesces_a_burst_before_and_during_a_call():
    async def scenario():
        first_started = asyncio.Event()
        release = asyncio.Event()
        delivered = asyncio.Queue()
        calls = []

        class Backend:
            async def complete(self, messages):
                calls.append(messages)
                if len(calls) == 1:
                    first_started.set()
                    await release.wait()
                return ModelReply("reply")

        async def on_reply(wakeup, _reply):
            delivered.put_nowait(wakeup)

        planner = PlannerWakeups(
            Backend(),
            lambda wakeup: [{"role": "user", "content": str(wakeup.count)}],
            on_reply,
            coalesce_for=0,
            min_interval=0,
            max_causes=2,
        )
        async with planner:
            planner.request(WakeupCause("step_blocked", "path obstructed"))
            for sequence in range(20):
                planner.request(
                    WakeupCause("observation:chat", evidence={"event_sequence": sequence})
                )
            await first_started.wait()
            for kind in ("chat", "party_invite", "transport_arrived", "chat"):
                planner.request(WakeupCause(f"observation:{kind}"))
            assert len(calls) == 1
            release.set()
            first, second = await delivered.get(), await delivered.get()

        assert [first.count, second.count] == [21, 4]
        assert [cause.kind for cause in first.causes] == ["step_blocked", "observation:chat"]
        assert first.causes[-1].evidence["event_sequence"] == 19
        assert [cause.kind for cause in second.causes] == [
            "observation:transport_arrived",
            "observation:chat",
        ]
        assert len(calls) == 2

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_inference_outage_retries_with_pending_evidence():
    async def scenario():
        delivered = asyncio.Future()
        attempts = 0

        class Backend:
            async def complete(self, _messages):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    planner.request(WakeupCause("observation:mail_arrived"))
                    raise InferenceUnavailable("offline")
                return ModelReply("recovered")

        async def reply(wakeup, _reply):
            delivered.set_result(wakeup)

        planner = PlannerWakeups(
            Backend(), lambda _: [], reply, coalesce_for=0, min_interval=0, retry_after=0.01
        )
        async with planner:
            planner.request(WakeupCause("step_blocked"))
            wakeup = await delivered
        assert attempts == 2
        assert wakeup.count == 2
        assert [cause.kind for cause in wakeup.causes] == [
            "step_blocked",
            "observation:mail_arrived",
        ]
        assert any(record["kind"] == "planner_unavailable" for record in planner.trace)

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_planner_attaches_runtime_inference_telemetry():
    async def scenario():
        delivered = asyncio.Event()

        class Backend:
            async def complete(self, _messages):
                return ModelReply(
                    "use the revised plan",
                    model="qwen-test",
                    usage={"prompt_tokens": 30, "completion_tokens": 4},
                )

        async def on_reply(_wakeup, _reply):
            delivered.set()

        telemetry = AgentTelemetry()
        planner = PlannerWakeups(
            Backend(),
            lambda _: [{"role": "user", "content": "plan"}],
            on_reply,
            coalesce_for=0,
            min_interval=0,
            telemetry=telemetry,
        )
        async with planner:
            planner.request(WakeupCause("step_blocked"))
            await delivered.wait()

        calls = telemetry.llm()["recent"]
        assert len(calls) == 1
        assert calls[0]["kind"] == "planner"
        assert calls[0]["model"] == "qwen-test"
        assert calls[0]["text"] == "use the revised plan"
        assert calls[0]["prompt_tokens"] == 30
        assert calls[0]["completion_tokens"] == 4

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_deadline_retries_planner_while_learning_has_its_slot():
    async def scenario():
        pool = InferenceAdmission(slots=2, planner_slots=1, planner_timeout=0.1)
        replies = asyncio.Queue()
        attempts = 0

        class Backend:
            async def complete(self, _messages):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    await asyncio.Future()
                return ModelReply("recovered")

        async def on_reply(wakeup, reply):
            replies.put_nowait((wakeup, reply))

        planner = PlannerWakeups(
            Backend(),
            lambda _: [],
            on_reply,
            coalesce_for=0,
            min_interval=0,
            retry_after=0.01,
            admission=pool,
            agent="same-agent",
        )
        async with pool.lease("same-agent", planner=False), planner:
            planner.request(WakeupCause("step_ready"))
            wakeup, reply = await replies.get()
            assert wakeup.id == 2
            assert reply.content == "recovered"
            assert pool.snapshot()["background_active"] == 1
        assert attempts == 2
        assert any(record["kind"] == "planner_deadline" for record in planner.trace)

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))
