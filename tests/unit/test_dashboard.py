import asyncio
import copy
import json

import pytest

from wowswarm.dashboard.server import Dashboard, Store


def report(guid="42"):
    return {
        "guid": guid,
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


def agent_activity():
    return {
        "goal": "Inspect the tower",
        "turn": 3,
        "phase": "running_policy",
        "updated_at": 10.0,
        "strategy": {
            "intent": "Walk to the tower",
            "plan": ["Follow the road"],
            "expectation": "The tower appears",
        },
        "decision": {
            "action": "run_skill",
            "intent": "Walk north",
            "summary": "",
            "skill": "travel",
        },
        "last_report": {
            "reason": "finished",
            "detail": "",
            "duration": 1.5,
            "result": '{"result":"arrived"}',
            "logs": ["watching"],
            "failed_actions": [{"action": "move_to", "reason": "no_path"}],
        },
        "messages": [
            {
                "kind": "say",
                "from": "Ragokara",
                "to": "",
                "subject": "",
                "text": "Meet at the tower",
            }
        ],
    }


def test_freshness_expiry_and_capacity_are_bounded_by_receipt_clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("wowswarm.dashboard.server.time.monotonic", lambda: now[0])
    monkeypatch.setattr("wowswarm.dashboard.server.MAX_CHARACTERS", 2)
    store = Store()
    store.put(report())
    assert not store.read("42")["stale"]
    assert store.read("42")["observed_at"] == 0  # client clock doesn't set freshness
    assert "stats" not in store.read()[0]
    now[0] += 5
    assert store.read("42")["stale"]
    store.put(report("43"))
    with pytest.raises(OverflowError):
        store.put(report("44"))
    store.put(report("43"))  # existing characters can still update at capacity
    now[0] += 115
    assert store.read("42") is None
    assert len(store.read()) == 1
    store.put(report("44"))


@pytest.mark.parametrize(
    "key,value",
    [
        ("guid", "-1"),
        ("guid", "0"),
        ("guid", "４２"),
        ("guid", str(2**64)),
        ("name", ""),
        ("stats", {"health": "bad"}),
        ("position", {"x": float("nan"), "y": 1, "z": 2, "o": 0}),
        ("observed_at", float("inf")),
        ("quests", [{}]),
        ("quests", [{}] * 21),
        ("level", True),
    ],
)
def test_bad_reports_do_not_replace_last_good_state(key, value):
    store = Store()
    store.put(report())
    bad = copy.deepcopy(report())
    bad[key] = value
    with pytest.raises(ValueError):
        store.put(bad)
    assert store.read("42")["name"] == "Observer"


def test_http_ingestion_assets_validation_and_unknown_routes():
    async def scenario():
        app = Dashboard()
        server = await asyncio.start_server(app.handle, "127.0.0.1", 0, limit=8192)
        async with server:
            port = server.sockets[0].getsockname()[1]

            async def request(path, body=None, extra=""):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                method = "GET" if body is None else "POST"
                payload = b"" if body is None else body
                writer.write(
                    (
                        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
                        f"Content-Length: {len(payload)}\r\n"
                        f"Content-Type: application/json\r\n{extra}\r\n"
                    ).encode()
                    + payload
                )
                await writer.drain()
                response = await reader.read()
                writer.close()
                await writer.wait_closed()
                head, content = response.split(b"\r\n\r\n", 1)
                return int(head.split()[1]), content

            assert (await request("/healthz")) == (200, b"ok")
            assert (await request("/api/characters")) == (200, b"[]")
            assert (await request("/api/telemetry", json.dumps(report()).encode()))[0] == 204
            code, content = await request("/api/characters/42")
            assert code == 200 and json.loads(content)["stats"]["health"] == 50
            assert (await request("/api/characters/99"))[0] == 404
            assert (await request("/api/telemetry", b"{}"))[0] == 400
            assert (await request("/api/telemetry", b"null"))[0] == 400
            assert (await request("/api/telemetry", b"x" * 32769))[0] == 413
            assert (await request("/api/telemetry", b"{}", "Origin: http://other\r\n"))[0] == 403
            assert (await request("/api/telemetry", b"{}", "Transfer-Encoding: chunked\r\n"))[
                0
            ] == 400
            for path in [
                "/",
                "/app.js",
                "/map.js",
                "/zonemap.js",
                "/style.css",
                "/maps/kalimdor.svg",
                "/maps/eastern-kingdoms.svg",
            ]:
                assert (await request(path))[0] == 200
            assert (await request("/../../config.py"))[0] == 404
            # Without extracted data there are no zone maps.
            assert (await request("/api/zones/0/12"))[0] == 404
            assert (await request("/api/continents")) == (200, b"[]")
            assert (await request("/zone-art/0-12.jpg"))[0] == 404

    asyncio.run(scenario())


def test_agent_activity_is_validated_and_only_sent_in_character_detail():
    store = Store()
    with_agent = report()
    with_agent["agent"] = agent_activity()

    store.put(with_agent)

    detail = store.read("42")
    assert detail["agent"]["goal"] == "Inspect the tower"
    assert detail["agent"]["messages"][0]["text"] == "Meet at the tower"
    assert "agent" not in store.read()[0]

    policy = {"source": "async def policy(g):\n    await g.sleep(10)\n", "truncated": False}
    with_agent["agent"]["running_policy"] = policy
    store.put(with_agent)
    detail = store.read("42")
    assert detail["agent"]["policy_preview"] == policy
    assert all(policy["source"] not in event["text"] for event in detail["activity_history"])

    with_agent["agent"] = {**agent_activity(), "phase": "thinking", "policy_preview": policy}
    store.put(with_agent)
    assert store.read("42")["agent"]["policy_preview"] == policy


def test_dashboard_accepts_the_long_term_reasoning_phase():
    store = Store()
    character = report()
    character["agent"] = {**agent_activity(), "phase": "long_term_reasoning"}

    store.put(character)

    assert store.read("42")["agent"]["phase"] == "long_term_reasoning"


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(phase="unknown"),
        lambda data: data["strategy"].update(plan=["x"] * 11),
        lambda data: data["decision"].update(action=7),
        lambda data: data["last_report"].update(duration=float("inf")),
        lambda data: data["last_report"].update(logs=["line"] * 9),
        lambda data: data["messages"][0].update(text="x" * 301),
        lambda data: data["messages"][0].update(extra="rejected"),
        lambda data: data.update(policy_preview={"source": "x" * 6001, "truncated": True}),
        lambda data: data.update(policy_preview={"source": "x", "truncated": "false"}),
    ],
)
def test_invalid_agent_activity_does_not_replace_last_good_state(change):
    store = Store()
    good = report()
    good["agent"] = agent_activity()
    store.put(good)
    bad = copy.deepcopy(good)
    change(bad["agent"])

    with pytest.raises(ValueError):
        store.put(bad)

    assert store.read("42")["agent"]["goal"] == "Inspect the tower"


def test_selected_character_history_deduplicates_reports_and_stays_isolated():
    store = Store()
    first = report()
    first["agent"] = agent_activity()
    store.put(first)

    history = store.read("42")["activity_history"]
    assert [event["kind"] for event in history] == [
        "goal",
        "plan",
        "decision",
        "policy",
        "say",
    ]
    assert history[0]["name"] == "Observer"
    assert "Inspect the tower" in history[0]["text"]
    store.put(copy.deepcopy(first))
    assert len(store.read("42")["activity_history"]) == 5

    update = copy.deepcopy(first)
    update["agent"]["phase"] = "thinking"
    update["agent"]["strategy"]["intent"] = "Check the notice board"
    update["agent"]["decision"]["action"] = "run_policy"
    update["agent"]["decision"]["intent"] = "Read the notice"
    update["agent"]["last_report"]["result"] = '{"result":"read"}'
    update["agent"]["messages"].append(
        {
            "kind": "mail",
            "from": "Brenna",
            "to": "",
            "subject": "Deadmines",
            "text": "Meet in Stormwind",
        }
    )
    store.put(update)

    history = store.read("42")["activity_history"]
    assert [event["kind"] for event in history[5:]] == [
        "plan",
        "status",
        "decision",
        "policy",
        "mail",
    ]
    assert "Check the notice board" in history[5]["text"]
    assert "Meet in Stormwind" in history[-1]["text"]
    assert "activity_history" not in store.read()[0]
    other = report("43")
    other["name"] = "SomeoneElse"
    other["agent"] = agent_activity()
    store.put(other)
    assert store.read("43")["activity_history"][0]["name"] == "SomeoneElse"
    assert len(store.read("42")["activity_history"]) == 10
