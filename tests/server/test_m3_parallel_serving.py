"""Opt-in serving benchmark with five disposable, server-observed live agents."""

import asyncio
import json
import math
import os
import shutil
import statistics
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.inference import (
    InferenceSettings,
    OpenAICompatibleBackend,
    ParallelBackend,
    QwenChatTokens,
)
from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    PlannerContext,
    PlannerWakeups,
    ReactionScheduler,
    Skill,
    SkillRef,
    SkillResult,
    WakeupCause,
    WorkPlan,
    WorkPlanStore,
    WorkStep,
)

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]
AGENTS = 5
BURSTS = 8


@dataclass
class Call:
    started: asyncio.Event = field(default_factory=asyncio.Event)
    requested_at: float = 0
    started_at: float = 0
    finished_at: float = 0
    observed_at: float = 0
    replied_at: float = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class GpuSample:
    time: float
    name: str
    utilization: int
    used_mib: int
    total_mib: int


async def sample_gpu(index):
    process = await asyncio.create_subprocess_exec(
        "nvidia-smi",
        "-i",
        index,
        "--query-gpu=name,utilization.gpu,memory.used,memory.total",
        "--format=csv,noheader,nounits",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await process.communicate()
    assert process.returncode == 0, errors.decode()
    name, utilization, used, total = output.decode().strip().split(", ")
    return GpuSample(
        asyncio.get_running_loop().time(), name, int(utilization), int(used), int(total)
    )


async def monitor_gpu(index, samples, stop):
    while not stop.is_set():
        samples.append(await sample_gpu(index))
        await asyncio.sleep(0.25)


def latency(values):
    ordered = sorted(values)
    return {
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
    }


def gpu_usage(samples):
    return {
        "samples": len(samples),
        "mean_utilization_percent": round(statistics.mean(s.utilization for s in samples), 1),
        "peak_utilization_percent": max(s.utilization for s in samples),
        "mean_used_mib": round(statistics.mean(s.used_mib for s in samples)),
        "peak_used_mib": max(s.used_mib for s in samples),
    }


async def walk(context):
    action = await context.action("move_to", *context.inputs["destination"], pathfind=False)
    assert action["result"] == "arrived", action
    return SkillResult("done")


async def play_during_call(stream, guid, destination, call, scheduler):
    async def observe():
        async for event in stream:
            position = event.data.get("position")
            if (
                event.data.get("guid") == guid
                and position
                and math.dist((position["x"], position["y"]), destination[:2]) < 0.75
            ):
                call.observed_at = asyncio.get_running_loop().time()
                return

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(observe())
        await call.started.wait()
        result = await scheduler.run(Skill("short-local-walk", walk), destination=destination)
        assert result == SkillResult("done")
    assert call.observed_at >= call.started_at


def test_five_live_agents_share_the_gpu_while_running_local_skills(world, tmp_path):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if tokenizer is None:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER to the serving model's Qwen tokenizer.json")
    assert shutil.which("nvidia-smi"), "nvidia-smi is required for the GPU benchmark"
    gpu_index = os.environ.get("WOWSWARM_BENCHMARK_GPU", "0")
    settings = replace(InferenceSettings.from_env(), temperature=0)
    counter = QwenChatTokens(tokenizer)

    async def scenario(new_client):
        backend = OpenAICompatibleBackend(settings)
        loop = asyncio.get_running_loop()
        baseline = [await sample_gpu(gpu_index) for _ in range(4)]
        assert "RTX 4090" in baseline[0].name, baseline[0].name
        await backend.complete(
            [{"role": "user", "content": "Reply with a JSON object with a readiness field."}],
            max_tokens=16,
        )

        clients = [await new_client() for _ in range(AGENTS)]
        players = [PlayerAPI(client) for client in clients]
        characters = [player.snapshot()["character"] for player in players]
        guids = [character["guid"] for character in characters]
        homes = [
            tuple(character["position"][axis] for axis in ("x", "y", "z"))
            for character in characters
        ]
        away = [(x + 5, y + 2, z) for x, y, z in homes]
        current_calls = {}
        current_replies = {}

        class MeasuredEndpoint:
            async def complete(self, messages, *, max_tokens=None):
                context = json.loads(messages[1]["content"])
                call = current_calls[context["observations"]["self"]["guid"]]
                call.started_at = loop.time()
                call.started.set()
                reply = await backend.complete(messages, max_tokens=max_tokens)
                call.finished_at = loop.time()
                call.prompt_tokens = reply.usage["prompt_tokens"]
                call.completion_tokens = reply.usage["completion_tokens"]
                assert 0 < call.prompt_tokens <= 4000
                assert 0 < call.completion_tokens <= 350
                return reply

        pool = ParallelBackend(MeasuredEndpoint())
        completed = []
        windows = []
        gpu_samples = []
        stop = asyncio.Event()
        peak_overlap = 0

        async with asyncio.TaskGroup() as lifecycle:
            lifecycle.create_task(monitor_gpu(gpu_index, gpu_samples, stop))
            try:
                async with AsyncExitStack() as sessions:
                    planners = []
                    schedulers = []
                    for guid, player in zip(guids, players, strict=True):
                        store = WorkPlanStore(tmp_path / f"{guid}.sqlite")
                        store.install(
                            guid,
                            WorkPlan(
                                "Survey the immediate Northshire training grounds, stay near the "
                                "starting area, and explain the next useful player action.",
                                (
                                    WorkStep(
                                        "observe-and-reposition",
                                        SkillRef("short-local-walk", "1"),
                                        "observe-area",
                                        fallback="Stay near the starting area.",
                                    ),
                                ),
                            ),
                        )

                        async def on_reply(_wakeup, reply, guid=guid):
                            current_calls[guid].replied_at = loop.time()
                            current_replies[guid].set_result(reply)

                        planner = PlannerWakeups(
                            pool,
                            PlannerContext(player, store, counter),
                            on_reply,
                            coalesce_for=0,
                            min_interval=0,
                        )
                        planners.append(await sessions.enter_async_context(planner))
                        schedulers.append(ReactionScheduler(player, {"move_to": player.move_to}))

                    for burst in range(BURSTS):
                        current_calls = {guid: Call() for guid in guids}
                        current_replies = {guid: loop.create_future() for guid in guids}
                        goals = away if burst % 2 == 0 else homes
                        async with asyncio.timeout(25), AsyncExitStack() as streams:
                            observations = [
                                await streams.enter_async_context(
                                    peer.observe_events(("entity_moved",))
                                )
                                for peer in (*players[1:], players[0])
                            ]
                            async with asyncio.TaskGroup() as local:
                                for guid, planner, scheduler, stream, goal in zip(
                                    guids, planners, schedulers, observations, goals, strict=True
                                ):
                                    call = current_calls[guid]
                                    local.create_task(
                                        play_during_call(stream, guid, goal, call, scheduler)
                                    )
                                    call.requested_at = loop.time()
                                    planner.request(
                                        WakeupCause(
                                            "survey",
                                            "next local survey segment",
                                            {"burst": burst + 1},
                                        )
                                    )
                                await asyncio.gather(
                                    *(call.started.wait() for call in current_calls.values())
                                )
                                peak_overlap = max(peak_overlap, pool.in_flight)
                                await asyncio.gather(*current_replies.values())

                        calls = list(current_calls.values())
                        assert max(call.started_at for call in calls) < min(
                            call.finished_at for call in calls
                        ), "the five backend requests must overlap"
                        for call in calls:
                            assert call.started_at <= call.observed_at < call.finished_at, call
                        windows.append(
                            (
                                min(call.started_at for call in calls),
                                max(call.finished_at for call in calls),
                            )
                        )
                        completed.extend(calls)
            finally:
                stop.set()

        active_gpu = [
            sample
            for sample in gpu_samples
            if any(start <= sample.time <= end for start, end in windows)
        ]
        assert len(active_gpu) > BURSTS
        assert peak_overlap == AGENTS
        assert pool.in_flight == pool.queued == 0
        assert len(completed) == AGENTS * BURSTS
        report = {
            "model": settings.model,
            "gpu": baseline[0].name,
            "gpu_total_mib": baseline[0].total_mib,
            "agents": AGENTS,
            "bursts": BURSTS,
            "calls": len(completed),
            "peak_overlapping_http_requests": peak_overlap,
            "local_moves_observed_while_pending": len(completed),
            "planner_latency_seconds": latency([c.replied_at - c.requested_at for c in completed]),
            "backend_latency_seconds": latency([c.finished_at - c.started_at for c in completed]),
            "burst_wall_seconds": latency([end - start for start, end in windows]),
            "forwarded_movement_seconds": latency(
                [c.observed_at - c.started_at for c in completed]
            ),
            "mean_prompt_tokens": round(statistics.mean(c.prompt_tokens for c in completed), 1),
            "mean_completion_tokens": round(
                statistics.mean(c.completion_tokens for c in completed), 1
            ),
            "gpu_before_warmup": gpu_usage(baseline),
            "gpu_during_requests": gpu_usage(active_gpu),
        }
        print(json.dumps(report, indent=2))
        report_path = Path(os.environ.get("WOWSWARM_BENCHMARK_REPORT", tmp_path / "serving.json"))
        write_report(report, report_path)

    world(scenario, timeout=300)
