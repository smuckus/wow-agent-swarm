import asyncio
import contextlib
from types import SimpleNamespace

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.telemetry import publish, report_loop, snapshot
from wowswarm.config import ServerSettings
from wowswarm.dashboard.server import Dashboard


def reporting_client():
    client = HeadlessClient(
        ServerSettings(navigation_url=None), "SECRET_ACCOUNT", "SECRET_PASSWORD"
    )
    enum = lambda name: SimpleNamespace(name=name)  # noqa: E731
    client.character = SimpleNamespace(
        name="Observer",
        race=enum("HUMAN"),
        class_type=enum("WARRIOR"),
        gender=enum("FEMALE"),
        level=1,
    )
    client.guid = 42
    client.map_id = 0
    client.position = Position(1, 2, 3, 0.25)
    base = F.PLAYER_QUEST_LOG_1_1
    client.objects.objects[42] = WorldObject(
        42,
        "player",
        {
            F.UNIT_HEALTH: 50,
            F.UNIT_MAXHEALTH: 100,
            F.UNIT_LEVEL: 3,
            F.PLAYER_XP: 200,
            F.PLAYER_NEXT_LEVEL_XP: 900,
            base: 7,
            base + 1: 2 | (3 << 6) | (1 << 24),
            base + 2: 12345,
            base + 57: 8,
            base + 58: (2 << 24),
        },
    )
    return client


def test_snapshot_uses_current_player_fields_without_secrets_or_nearby_objects():
    client = reporting_client()
    client.objects.objects[99] = WorldObject(99, "player", name="SomeoneElse")
    client.quests = {7: {"title": "Learned quest title"}}
    client.agent_status = {
        "goal": "Observe the valley",
        "turn": 2,
        "phase": "thinking",
        "updated_at": 1.0,
        "strategy": {"intent": "Look around", "plan": [], "expectation": "See a creature"},
        "decision": None,
        "last_report": None,
        "messages": [],
    }
    data = snapshot(client)
    assert data["level"] == 3
    assert data["position"] == {"x": 1, "y": 2, "z": 3, "o": 0.25}
    assert data["stats"]["health"] == 50
    assert data["quests"][0] == {
        "quest_id": 7,
        "slot": 0,
        "counts": [2, 3, 0, 0],
        "complete": True,
        "failed": False,
        "timer": 12345,
        "title": "Learned quest title",
    }
    assert data["quests"][1]["slot"] == 19
    assert data["quests"][1]["failed"]
    assert data["agent"]["goal"] == "Observe the valley"
    data["agent"]["goal"] = "changed"
    assert client.agent_status["goal"] == "Observe the valley"
    assert "SECRET" not in str(data) and "SomeoneElse" not in str(data)
    client.objects.clear()
    assert snapshot(client)["quests"] == []


def test_client_report_reaches_real_http_handler_and_close_cancels_reporting():
    async def scenario():
        app = Dashboard()
        server = await asyncio.start_server(app.handle, "127.0.0.1", 0, limit=8192)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            client = reporting_client()
            client.agent_status = {
                "goal": "Observe through telemetry",
                "turn": 0,
                "phase": "running_policy",
                "updated_at": 1.0,
                "strategy": {"intent": "", "plan": [], "expectation": ""},
                "decision": None,
                "last_report": None,
                "messages": [],
                "policy_preview": {"source": "🐉" * 6000, "truncated": False},
            }
            task = asyncio.create_task(report_loop(client, url))
            client._tasks.append(task)
            async with asyncio.timeout(2):
                while not app.store.read("42"):
                    await asyncio.sleep(0.01)
            assert app.store.read("42")["quests"][0]["quest_id"] == 7
            assert app.store.read("42")["agent"]["goal"] == "Observe through telemetry"
            assert "policy_preview" not in app.store.read("42")["agent"]
            assert "policy_preview" in client.agent_status
            await client.close()
            assert task.cancelled() and client.closed.is_set()

    asyncio.run(scenario())


def test_unavailable_dashboard_does_not_stop_report_loop_or_gameplay(monkeypatch):
    attempts = []

    async def fail(url, data):
        attempts.append(data)
        raise OSError("offline")

    monkeypatch.setattr("wowswarm.client.telemetry.publish", fail)

    async def scenario():
        client = reporting_client()
        task = asyncio.create_task(report_loop(client, "http://127.0.0.1:1"))
        try:
            await asyncio.sleep(0.02)
            assert not task.done() and len(attempts) == 1
            client.position.x = 99
            await asyncio.sleep(1.05)
            assert len(attempts) == 2 and attempts[1]["position"]["x"] == 99
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_hanging_http_exchange_times_out_and_closes_socket():
    async def scenario():
        closed = asyncio.Event()

        async def hang(reader, writer):
            await reader.read()
            closed.set()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(hang, "127.0.0.1", 0)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            try:
                await publish(url, snapshot(reporting_client()))
            except TimeoutError:
                pass
            else:
                raise AssertionError("publisher should time out")
            await asyncio.wait_for(closed.wait(), 1)

    asyncio.run(scenario())


def test_telemetry_settings_can_be_disabled_or_redirected():
    assert ServerSettings.from_env({"WOWSWARM_DASHBOARD_URL": ""}).dashboard_url is None
    assert (
        ServerSettings.from_env({"WOWSWARM_DASHBOARD_URL": "http://dashboard:8091"}).dashboard_url
        == "http://dashboard:8091"
    )
