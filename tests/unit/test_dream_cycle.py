import asyncio

import pytest

from wowswarm.runtime.dream_cycle import DreamCycle, DreamFleet, sleep_notice, upcoming_sleep


def test_dream_cycle_reviews_only_after_sleep_and_wakes_after_failure():
    events = []

    async def sleep():
        events.append("sleep")

    async def warn(agents, deadline):
        events.append("warn" if deadline else "clear")

    async def finish():
        events.append("unload")

    async def wake():
        events.append("wake")

    async def review(agent, start, end):
        assert (start, end) == (100, 3700)
        events.append(agent)
        if agent == "first":
            raise ValueError("invalid draft")

    cycle = DreamCycle(DreamFleet(sleep, finish, wake, warn), review, warning_seconds=0)
    result = asyncio.run(cycle.run(["first", "second", "second"], 100))
    assert events == ["sleep", "first", "second", "unload", "wake"]
    assert result == {"first": "failed: invalid draft", "second": "reviewed"}


def test_dream_cycle_wakes_fleet_when_cancelled():
    events = []

    async def sleep():
        events.append("sleep")

    async def warn(agents, deadline):
        events.append("warn" if deadline else "clear")

    async def finish():
        events.append("unload")

    async def wake():
        events.append("wake")

    async def review(agent, start, end):
        await asyncio.get_running_loop().create_future()

    async def run():
        cycle = DreamCycle(DreamFleet(sleep, finish, wake, warn), review, warning_seconds=0)
        task = asyncio.create_task(cycle.run(["first"], 100))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert events == ["sleep", "unload", "wake"]


def test_warning_precedes_disconnect_and_is_cleared(tmp_path):
    events = []

    async def warn(agents, deadline):
        assert agents == ("one",)
        events.append("warning" if deadline else "clear")
        sleep_notice(tmp_path, deadline or None)

    async def sleep():
        assert upcoming_sleep(tmp_path)["seconds_until_logout"] == 0
        events.append("sleep")

    async def finish():
        events.append("unload")

    async def wake():
        assert upcoming_sleep(tmp_path) is None
        events.append("wake")

    async def review(agent, start, end):
        events.append("review")

    asyncio.run(
        DreamCycle(
            DreamFleet(sleep, finish, wake, warn),
            review,
            warning_seconds=0.01,
        ).run(["one"], 100)
    )
    assert events == ["warning", "sleep", "review", "unload", "clear", "wake"]
