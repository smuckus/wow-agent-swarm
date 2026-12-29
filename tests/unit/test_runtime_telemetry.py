import asyncio
import json
from types import SimpleNamespace

from wowswarm.client.journal import Journal
from wowswarm.dashboard.server import Dashboard, validate_lifecycle, validate_llm
from wowswarm.inference import ModelReply
from wowswarm.runtime import (
    AgentTelemetry,
    SkillLibrary,
    SkillRef,
    WorkPlan,
    WorkPlanStore,
    WorkStep,
)
from wowswarm.runtime.lifecycle import agent_lifecycle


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


def test_runtime_report_publishes_journal_and_llm_to_real_dashboard(monkeypatch, tmp_path):
    async def scenario():
        closed = asyncio.Event()
        journal = Journal()
        journal.record("quest_accepted", quest_id=790)
        client = type("Client", (), {"journal": journal, "closed": closed, "guid": 42})()
        telemetry = AgentTelemetry().attach(client)
        library = SkillLibrary(tmp_path / "skills.sqlite", {"impl": lambda _: None})
        for index in range(25):
            library.save(SkillRef(f"skill_{index:02}", "1"), "impl")
        telemetry.track_skills(library)
        telemetry.track_lifecycle(tmp_path, SimpleNamespace(trace=()))
        control = {
            "policy": "balanced",
            "last_decision": {
                "phase": "contact",
                "tactic": "retreat",
                "reason": "Two attackers closed in.",
                "private": "unpublished detail",
            },
            "metrics": {"local_actions": 4, "superseded": 1, "planner_calls": 2},
            "encounters": {
                "completed": 12,
                "active": {"attacker_count": 2, "contact": True, "last_choice": "retreat"},
                "recent": [{"returned_to_work": True, "deaths": 1}],
            },
            "intention": {
                "objective": "Return with a crafted item.",
                "status": "reconsider",
                "fallback": "Check the recipe.",
                "progress": {"verified_count": 0},
                "prerequisites": [
                    {"path": ["character", "alive"], "status": "contradicted", "observed": False}
                ],
            },
        }
        (tmp_path / "control.json").write_text(json.dumps(control))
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
                while not {"skill_count", "lifecycle"} <= (dashboard.store.read("42") or {}).keys():
                    await asyncio.sleep(0.01)
            stored = dashboard.store.read("42")
            assert stored["name"] == "Observer"
            assert stored["journal"][0]["kind"] == "quest_accepted"
            assert stored["llm"] == {"active": None, "recent": []}
            assert stored["skill_count"] == 25
            received = stored["lifecycle"]["control"]
            assert received["policy"] == control["policy"]
            assert received["metrics"] == control["metrics"]
            assert received["encounters"] == control["encounters"]
            assert received["last_decision"]["tactic"] == "retreat"
            assert "private" not in received["last_decision"]
            assert received["intention"]["prerequisites"] == [
                {"path": "character.alive", "status": "contradicted", "observed": False}
            ]
            assert stored["lifecycle"]["control"] == agent_lifecycle(tmp_path)["control"]
            page = dashboard.store.read_skills("42", "skill", False, 12)
            assert len(page["cards"]) == 12 and page["cards"][0]["name"] == "skill_12"
            assert dashboard.store.read_skills("42", "skill_24", False, 0)["matches"] == 1
            assert dashboard.store.read_skills("42", "", True, 0)["matches"] == 0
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
            return ModelReply('{"action":"choose_dialog_option","option":2}')

    async def scenario():
        telemetry = AgentTelemetry()
        backend = telemetry.wrap_backend(Backend())
        messages = [{"role": "user", "content": "choose"}]
        first = await backend.complete(messages)
        second = await backend.complete(messages)
        reaction = {"skill": "defend", "status": "needs_replan", "reason": "out of range"}
        telemetry.record_action_result(
            first.call_id,
            "interrupted",
            "Reaction interrupted this action.",
            reaction=reaction,
        )
        telemetry.record_action_result(second.call_id, "done", "Learned directions")
        await backend.complete(messages)
        first_call, second_call, latest_call = telemetry.llm()["recent"]
        assert first_call["action_result"] == {
            "status": "interrupted",
            "reason": "Reaction interrupted this action.",
            "reaction": reaction,
        }
        assert second_call["action_result"] == {"status": "done", "reason": "Learned directions"}
        assert "action_result" not in latest_call

    asyncio.run(scenario())


def test_lifecycle_exposes_checkpoint_public_reason_and_learning_evidence(tmp_path):
    store = WorkPlanStore(tmp_path / "work.sqlite")
    store.install(
        "42",
        WorkPlan(
            "Find the recipient",
            (
                WorkStep(
                    "initial",
                    SkillRef("follow_road", "43"),
                    "observe",
                    inputs={"heading": "N", "yards": 0, "avoid_combat": False, "_internal": True},
                ),
            ),
        ),
    )
    events = [
        {
            "kind": "planner",
            "t": 10,
            "response": json.dumps(
                {
                    "action": "follow_road",
                    "reason": "The sign pointed north.",
                    "reasoning": "debug scratchpad",
                    "args": {"heading": "N", "choice": "1", "target": "long " * 150},
                }
            ),
        },
        {"kind": "step", "t": 11, "action": "follow_road", "result": "Reached the junction."},
    ]
    (tmp_path / "decisions.jsonl").write_text("".join(json.dumps(row) + chr(10) for row in events))
    (tmp_path / "episodes").mkdir()
    (tmp_path / "learning").mkdir()
    episode = "12-episode-death.json"
    (tmp_path / "episodes" / episode).write_text(
        json.dumps(
            {
                "kind": "death",
                "recorded_at": 12,
                "active_attempt": {"action": "search"},
            }
        )
    )
    (tmp_path / "learning" / episode).write_text(
        json.dumps(
            {
                "status": "reflected",
                "reflection": {
                    "observation": "A pack blocked the route.",
                    "strategy": "Check the other fork.",
                    "event_sequences": [15],
                },
            }
        )
    )
    payload = agent_lifecycle(
        tmp_path,
        [
            {
                "kind": "skill_started",
                "invocation": 1,
                "skill": "follow_road",
                "revision": "43",
                "inputs": {"heading": "N", "avoid_combat": False},
            },
            {
                "kind": "skill_started",
                "invocation": 2,
                "parent_invocation": 1,
                "skill": "scout",
                "revision": "43",
            },
            {"kind": "skill_completed", "invocation": 2},
        ],
    )
    assert payload["plan"]["skill"] == "follow_road"
    assert payload["plan"]["arguments"] == "heading=N · yards=0 · avoid_combat=false"
    assert payload["decision"]["reason"] == "The sign pointed north."
    arguments = payload["decision"]["arguments"]
    assert arguments.startswith('heading=N · choice="1" · target=long ')
    assert arguments.endswith("…")
    assert len(arguments) < 100
    assert "scratchpad" not in json.dumps(payload)
    assert [row["skill"] for row in payload["active_skills"]] == ["follow_road"]
    assert payload["active_skills"][0]["arguments"] == "heading=N · avoid_combat=false"
    assert payload["timeline"][0]["detail"] == "Reached the junction."
    assert payload["episodes"][0]["strategy"] == "Check the other fork."
    assert payload["episodes"][0]["evidence"] == [15]


def test_slow_detail_post_cannot_delay_live_updates_or_queue_more_posts(monkeypatch, tmp_path):
    from wowswarm.runtime import telemetry as module

    async def scenario():
        client = SimpleNamespace(closed=asyncio.Event(), guid=42, journal=Journal())
        telemetry = AgentTelemetry()
        telemetry.track_lifecycle(tmp_path, SimpleNamespace(trace=[]))
        pending = asyncio.Event()
        updates = []
        posts = []

        async def live(url, report):
            if pending.is_set():
                updates.append(report)
                if len(updates) == 3:
                    client.closed.set()

        async def slow(*args):
            posts.append("start")
            pending.set()
            try:
                await asyncio.Event().wait()
            finally:
                posts.append("stop")

        monkeypatch.setattr(module, "publish", live)
        monkeypatch.setattr(module, "publish_lifecycle", slow)
        monkeypatch.setattr(telemetry, "report", lambda _: len(updates))
        await asyncio.wait_for(telemetry.publish_loop(client, "test", interval=0.01), 2)
        assert updates == [0, 1, 2]
        assert posts == ["start", "stop"]

    asyncio.run(scenario())


def test_unchanged_recordings_are_read_once_but_learning_result_and_activity_stay_live(
    tmp_path, monkeypatch
):
    from wowswarm.runtime import lifecycle

    episode = tmp_path / "episodes" / "one.json"
    result = tmp_path / "learning" / episode.name
    episode.parent.mkdir()
    result.parent.mkdir()
    episode.write_text('{"kind":"death"}')
    reads = []
    read = lifecycle._read_json

    def observe(path):
        if path == episode:
            reads.append(path)
        return read(path)

    monkeypatch.setattr(lifecycle, "_read_json", observe)

    def latest():
        return agent_lifecycle(tmp_path)["episodes"][0]

    assert latest()["status"] == "captured"
    assert latest()["kind"] == "death"
    assert len(reads) == 1
    result.write_text('{"status":"tested","reflection":{"event_sequences":[12]}}')
    assert latest()["status"] == "tested"
    latest()["evidence"].append(14)
    assert latest()["evidence"] == [12]
    (tmp_path / "learning-activity.json").write_text('{"episode":"one.json","stage":"published"}')
    assert latest()["status"] == "published"
    episode.write_text('{"kind":"action_cycle"}')
    assert latest()["kind"] == "action_cycle"


def test_local_plan_telemetry_keeps_selection_separate_from_result(tmp_path):
    records = [
        dict(
            kind="local_progress",
            t=9,
            seconds_without_progress=101,
            blockers=[{"reason": "action_cycle", "args": "private"}],
        ),
        dict(
            kind="local_plan",
            t=10,
            elapsed_ms=2.5,
            options=[
                dict(
                    goal=dict(kind="defeated"),
                    subject="Wolf",
                    steps=[dict(action="fight", target="0xF", _internal="private")],
                )
            ],
        ),
        dict(kind="step", t=11, action="fight", status="interrupted", result="Out of reach"),
    ]
    path = tmp_path / "decisions.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    payload = validate_lifecycle(agent_lifecycle(tmp_path))
    assert payload["decision"] == {}
    assert payload["local_plan"] == dict(
        time=10,
        elapsed_ms=2.5,
        options=1,
        sequence="fight",
        action="fight",
        subject="Wolf",
        target="0xF",
        effect="defeated",
        seconds_without_progress=101,
        blocker="action_cycle",
    )
    assert "private" not in json.dumps(payload)
    assert payload["timeline"][-1]["status"] == "interrupted"
    with path.open("a") as trace:
        print(json.dumps(dict(kind="local_plan", t=12, options=[])), file=trace)
    assert validate_lifecycle(agent_lifecycle(tmp_path))["local_plan"] == {"time": 12, "options": 0}
    with path.open("a") as trace:
        print(json.dumps(dict(kind="planner", t=13, response='{"action":"rest"}')), file=trace)
    assert not agent_lifecycle(tmp_path)["local_plan"]


def test_live_ranking_has_bounded_signed_scores_and_reverts_after_combat():
    from wowswarm.dashboard.server import validate_ranking

    telemetry = AgentTelemetry()
    options = [
        dict(
            score=score,
            steps=[dict(action="move_by_bearing", heading=h, yards=30, _private="hidden")],
        )
        for score, h in [(1, "N"), (0, "NE"), (-0.1, "W"), (-1, "S")]
    ]
    telemetry.set_plan_choices(options)
    active = validate_ranking(telemetry.fields()["ranking"])
    assert active["source"] == "planner"
    assert [r["score"] for r in active["rows"]] == [1, 0, -0.1]
    assert [r["selected"] for r in active["rows"]] == [True, False, False]
    assert active["rows"][0]["detail"] == "N 30 yd"
    assert "hidden" not in json.dumps(active)
    probe = [dict(action="Cast", rank=i, score=-i, selected=i == 6) for i in (1, 2, 3, 6)]
    telemetry.set_combat_choices(probe)
    combat = validate_ranking(telemetry.fields()["ranking"])
    assert combat["source"] == "combat" and combat["rows"][-1]["rank"] == 6
    assert not validate_ranking(dict(combat, rows=probe[:3]))
    assert not validate_ranking(dict(combat, rows=[*probe, probe[-1]]))
    assert not validate_ranking(
        dict(combat, rows=[dict(probe[0], selected=True, score=float("nan"))])
    )
    telemetry.set_combat_choices([])
    assert validate_ranking(telemetry.fields()["ranking"]) == active
    telemetry.set_plan_choices([])
    assert "ranking" not in telemetry.fields()
