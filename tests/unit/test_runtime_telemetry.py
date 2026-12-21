import asyncio

from wowswarm.client.journal import Journal
from wowswarm.dashboard.server import Dashboard, validate_llm
from wowswarm.inference import ModelReply
from wowswarm.runtime import AgentTelemetry


def test_journal_telemetry_keeps_player_visible_high_signal_events():
    journal = Journal()
    journal.record("move_sample", position={"x": 1, "y": 2, "z": 3})
    journal.record("chat", chat_type="say", sender="Mira", message="Meet at the gate")
    journal.record("chat", chat_type="whisper", sender="Private", message="not visible")
    journal.record("quest_accepted", quest_id=790, guid="0x10")

    client = type("Client", (), {"journal": journal})()
    telemetry = AgentTelemetry().attach(client)
    assert telemetry.journal() == [
        {
            "seq": 1,
            "t": telemetry.journal()[0]["t"],
            "kind": "chat",
            "text": "Mira [say]: Meet at the gate",
        },
        {
            "seq": 2,
            "t": telemetry.journal()[1]["t"],
            "kind": "quest_accepted",
            "text": "quest accepted: quest_id=790",
        },
    ]

    journal.record("move_sample", position={"x": 4, "y": 5, "z": 6})
    journal.record("quest_rewarded", quest_id=790, experience_reward=450)
    assert telemetry.journal()[-1]["seq"] == 3
    assert telemetry.journal()[-1]["kind"] == "quest_rewarded"
    assert "experience_reward=450" not in telemetry.journal()[-1]["text"]
    assert "quest_id=790" in telemetry.journal()[-1]["text"]

    telemetry.detach()
    journal.record("quest_rewarded", quest_id=804, experience_reward=110)
    assert len(telemetry.journal()) == 3


def test_runtime_backend_streams_model_output_into_llm_feed():
    async def scenario():
        release = asyncio.Event()
        started = asyncio.Event()

        class StreamingBackend:
            async def complete_stream(self, _messages, on_delta, *, max_tokens=None):
                assert max_tokens == 80
                on_delta("hel")
                started.set()
                await release.wait()
                on_delta("hello")
                return ModelReply(
                    "hello",
                    model="demo-model",
                    usage={"prompt_tokens": 12, "completion_tokens": 3},
                    finish_reason="stop",
                )

        telemetry = AgentTelemetry()
        backend = telemetry.wrap_backend(StreamingBackend(), kind="planner")
        task = asyncio.create_task(
            backend.complete([{"role": "user", "content": "plan"}], max_tokens=80)
        )
        await started.wait()
        async with asyncio.timeout(1):
            while not telemetry.llm()["active"]:
                await asyncio.sleep(0.01)
        active = telemetry.llm()["active"]
        assert active["status"] == "streaming"
        assert active["kind"] == "planner"
        assert active["input"] == "plan"
        assert active["text"] == "hel"
        assert validate_llm(telemetry.llm()) == telemetry.llm()

        release.set()
        reply = await task
        assert reply.content == "hello"
        llm = telemetry.llm()
        assert llm["active"] is None
        assert llm["recent"][0]["input"] == "plan"
        assert llm["recent"] == [
            {
                **llm["recent"][0],
                "id": 1,
                "kind": "planner",
                "model": "demo-model",
                "status": "completed",
                "text": "hello",
                "prompt_tokens": 12,
                "completion_tokens": 3,
                "finish_reason": "stop",
            }
        ]
        assert validate_llm(llm) == llm

    asyncio.run(scenario())


def test_runtime_report_publishes_journal_and_llm_to_real_dashboard(monkeypatch):
    async def scenario():
        closed = asyncio.Event()
        journal = Journal()
        journal.record("quest_accepted", quest_id=790)
        client = type("Client", (), {"journal": journal, "closed": closed})()
        telemetry = AgentTelemetry().attach(client)
        base = {
            "guid": "42",
            "name": "Observer",
            "race": "human",
            "class": "warrior",
            "gender": "female",
            "level": 1,
            "map": 0,
            "xp": 0,
            "next_level_xp": 400,
            "observed_at": 0,
            "position": {"x": 1, "y": 2, "z": 3, "o": 0},
            "stats": {"health": 50},
            "quests": [],
        }
        monkeypatch.setattr(
            "wowswarm.runtime.telemetry.snapshot",
            lambda current: base,
        )
        dashboard = Dashboard()
        server = await asyncio.start_server(dashboard.handle, "127.0.0.1", 0, limit=8192)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            task = asyncio.create_task(telemetry.publish_loop(client, url))
            async with asyncio.timeout(2):
                while dashboard.store.read("42") is None:
                    await asyncio.sleep(0.01)
            stored = dashboard.store.read("42")
            assert stored["name"] == "Observer"
            assert stored["journal"][0]["kind"] == "quest_accepted"
            assert stored["llm"] == {"active": None, "recent": []}
        closed.set()
        await asyncio.wait_for(task, 1)
        telemetry.detach()

    asyncio.run(scenario())


def test_fixture_and_runtime_share_one_dashboard_publisher(monkeypatch):
    async def scenario():
        client = type("Client", (), {"journal": Journal(), "closed": asyncio.Event()})()
        publishers = []

        async def publish(telemetry, current, url):
            publishers.append((telemetry, current, url))
            await current.closed.wait()

        monkeypatch.setattr(AgentTelemetry, "publish_loop", publish)
        async with AgentTelemetry.session(client, "http://dashboard") as fixture_telemetry:
            client.journal.record("quest_accepted", quest_id=790)
            async with AgentTelemetry.session(client, "http://dashboard") as runtime_telemetry:
                assert runtime_telemetry is fixture_telemetry
                await asyncio.sleep(0)
                assert publishers == [(fixture_telemetry, client, "http://dashboard")]
                runtime_telemetry.set_inference({"active": {"id": 1}, "recent": []})
                assert fixture_telemetry.llm()["active"] == {"id": 1}
            client.journal.record("quest_rewarded", quest_id=790)
            assert [row["kind"] for row in fixture_telemetry.journal()] == [
                "quest_accepted",
                "quest_rewarded",
            ]
        client.journal.record("quest_rewarded", quest_id=804)
        assert len(fixture_telemetry.journal()) == 2

    asyncio.run(scenario())


def test_action_results_stay_with_their_planner_call():
    class Backend:
        async def complete(self, _messages, **_options):
            return ModelReply('{"action":"gossip","option":2}')

    async def scenario():
        telemetry = AgentTelemetry()
        backend = telemetry.wrap_backend(Backend())
        messages = [{"role": "user", "content": "choose"}]
        first = await backend.complete(messages)
        second = await backend.complete(messages)
        telemetry.record_action_result(first.call_id, "needs_replan", "not_readable")
        telemetry.record_action_result(second.call_id, "done", "Learned directions")
        await backend.complete(messages)
        first_call, second_call, latest_call = telemetry.llm()["recent"]
        assert first_call["action_result"] == {"status": "needs_replan", "reason": "not_readable"}
        assert second_call["action_result"] == {"status": "done", "reason": "Learned directions"}
        assert "action_result" not in latest_call

    asyncio.run(scenario())
