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


def inventory():
    return {
        "items": {
            "25": {
                "name": "Worn Shortsword",
                "quality": "poor",
                "category": "Weapon",
                "subtype": "One-handed sword",
                "display_id": 9001,
                "item_level": 2,
                "required_level": 1,
            },
            "117": {
                "name": "Tough Jerky",
                "quality": "normal",
                "category": "Consumable",
                "subtype": "Cheese or bread",
                "display_id": 9002,
                "item_level": 5,
                "required_level": 1,
            },
            "4500": {
                "name": "Linen Bag",
                "quality": "normal",
                "category": "Bag",
                "subtype": "",
                "display_id": 9003,
                "item_level": 5,
                "required_level": 0,
            },
        },
        "equipment": [{"entry": 25, "count": 1}] + [None] * 18,
        "bags": [
            {
                "name": "Backpack",
                "bag_entry": 0,
                "slots": [{"entry": 117, "count": 3}] + [None] * 15,
            },
            {
                "name": "Linen Bag",
                "bag_entry": 4500,
                "slots": [None, None, {"entry": 117, "count": 5}, None],
            },
        ],
    }


def reasoning_entry(turn=1, summary="The route loops back to the same field."):
    return {
        "turn": turn,
        "t": 1700000000.0 + turn,
        "summary": summary,
        "diagnosis": "The character keeps returning to an already visited area.",
        "next_test": "Move toward unvisited map geography before searching again.",
        "memory_updates": 1,
        "strategy_updated": True,
        "model_turns": 2,
        "duration_seconds": 14.25,
    }


def quest_with_objectives():
    empty = {
        "creature_id": 0,
        "kill_count": 0,
        "required_item_id": 0,
        "required_item_count": 0,
        "label": "",
    }
    return {
        "quest_id": 7,
        "slot": 0,
        "counts": [3, 0, 0, 0],
        "complete": False,
        "failed": False,
        "timer": 0,
        "title": "Kobold Camp Cleanup",
        "objective_text": "Kill 10 Kobold Vermin, then return to Marshal McBride.",
        "objective_lines": ["", "", "", ""],
        "objectives": [
            {
                "creature_id": 6,
                "kill_count": 10,
                "required_item_id": 0,
                "required_item_count": 0,
                "label": "Kobold Vermin",
            },
            empty.copy(),
            empty.copy(),
            empty.copy(),
        ],
    }


def inference_stream():
    return {
        "active": {
            "id": 2,
            "kind": "decision",
            "model": "local-model",
            "status": "streaming",
            "text": '{"action":"run_policy"',
            "duration_seconds": 1.25,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "finish_reason": "",
            "error": "",
            "started_at": 1002.0,
            "updated_at": 1003.25,
        },
        "recent": [
            {
                "id": 1,
                "kind": "decision",
                "model": "local-model",
                "status": "completed",
                "text": '{"action":"finish"}',
                "duration_seconds": 2.5,
                "prompt_tokens": 100,
                "completion_tokens": 12,
                "finish_reason": "stop",
                "error": "",
                "started_at": 998.0,
                "updated_at": 1000.5,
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
            assert (await request("/api/item-icons/123"))[0] == 404

    asyncio.run(scenario())


def test_agent_activity_is_validated_and_only_sent_in_character_detail():
    store = Store()
    with_agent = report()
    with_agent["agent"] = agent_activity()

    store.put(with_agent)

    detail = store.read("42")
    assert detail["agent"]["goal"] == "Inspect the tower"
    assert detail["agent"]["messages"][0]["text"] == "Meet at the tower"
    assert detail["agent"]["reasoning"] == []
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


def test_inventory_is_validated_and_only_sent_in_character_detail():
    store = Store()
    character = report()
    character["inventory"] = inventory()

    store.put(character)

    assert store.read("42")["inventory"] == inventory()
    assert "inventory" not in store.read()[0]


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(extra={}),
        lambda data: data["items"]["117"].update(quality="mythic"),
        lambda data: data["items"]["117"].update(quality=[]),
        lambda data: data["items"]["117"].update(name="x" * 65),
        lambda data: data["items"]["117"].update(display_id=True),
        lambda data: data["equipment"].pop(),
        lambda data: data["bags"][0].update(slots=[None] * 65),
        lambda data: data["bags"][0]["slots"].__setitem__(0, {"entry": 999, "count": 1}),
        lambda data: data["bags"][0]["slots"][0].update(count=0),
        lambda data: data["bags"][1].update(bag_entry=999),
        lambda data: data.update(bags=data["bags"] * 3),
    ],
)
def test_invalid_inventory_does_not_replace_last_good_state(change):
    store = Store()
    good = report()
    good["inventory"] = inventory()
    store.put(good)
    bad = copy.deepcopy(good)
    change(bad["inventory"])

    with pytest.raises(ValueError):
        store.put(bad)

    assert store.read("42")["inventory"] == inventory()


def test_quest_objectives_are_validated_and_preserved_in_character_detail():
    store = Store()
    character = report()
    character["quests"] = [quest_with_objectives()]

    store.put(character)

    assert store.read("42")["quests"] == [quest_with_objectives()]


def test_inference_stream_is_validated_and_only_sent_in_character_detail():
    store = Store()
    character = report()
    character["inference"] = inference_stream()

    store.put(character)

    assert store.read("42")["inference"] == inference_stream()
    assert "inference" not in store.read()[0]


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data["active"].update(status="completed"),
        lambda data: data["active"].update(text="x" * 6001),
        lambda data: data["recent"][0].update(text="x" * 2501),
        lambda data: data.update(recent=data["recent"] * 5),
        lambda data: data["active"].update(prompt_tokens=-1),
        lambda data: data["active"].update(duration_seconds=float("inf")),
        lambda data: data["active"].update(extra="rejected"),
        lambda data: data["recent"][0].update(status="unknown"),
        lambda data: data["recent"][0].pop("model"),
    ],
)
def test_invalid_inference_streams_do_not_replace_last_good_state(change):
    store = Store()
    good = report()
    good["inference"] = inference_stream()
    store.put(good)
    bad = copy.deepcopy(good)
    change(bad["inference"])

    with pytest.raises(ValueError):
        store.put(bad)

    assert store.read("42")["inference"] == inference_stream()


@pytest.mark.parametrize(
    "change",
    [
        lambda quest: quest.update(objective_text="x" * 241),
        lambda quest: quest.update(objective_lines=[""] * 5),
        lambda quest: quest.update(objective_lines=[123]),
        lambda quest: quest.update(objectives=quest["objectives"] * 2),
        lambda quest: quest["objectives"][0].update(kill_count=-1),
        lambda quest: quest["objectives"][0].update(label="x" * 49),
        lambda quest: quest["objectives"][0].pop("label"),
        lambda quest: quest["objectives"][0].update(extra="rejected"),
    ],
)
def test_invalid_quest_objectives_do_not_replace_last_good_state(change):
    store = Store()
    good = report()
    good["quests"] = [quest_with_objectives()]
    store.put(good)
    bad = copy.deepcopy(good)
    change(bad["quests"][0])

    with pytest.raises(ValueError):
        store.put(bad)

    assert store.read("42")["quests"] == [quest_with_objectives()]


def test_item_icon_manifest_is_filtered_and_served_with_cache_header(tmp_path, monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"fixture"
    (tmp_path / "boots.png").write_bytes(png)
    (tmp_path / "fake.png").write_bytes(b"not an image")
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "123": "boots.png",
                "124": "fake.png",
                "125": "missing.png",
                "126": "../secret.png",
                "not-a-number": "boots.png",
            }
        )
    )
    monkeypatch.setenv("WOWSWARM_DASHBOARD_ICON_DIR", str(tmp_path))
    app = Dashboard()
    assert app.icon_manifest == {"123": "boots.png", "124": "fake.png", "125": "missing.png"}

    async def scenario():
        server = await asyncio.start_server(app.handle, "127.0.0.1", 0, limit=8192)
        async with server:
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /api/item-icons/123 HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()
            head, content = response.split(b"\r\n\r\n", 1)
            assert b"200 Response" in head
            assert b"Content-Type: image/png" in head
            assert b"Cache-Control: private, max-age=86400" in head
            assert content == png

            for path in ("/api/item-icons/124", "/api/item-icons/126", "/api/item-icons/999"):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
                await writer.drain()
                response = await reader.read()
                writer.close()
                await writer.wait_closed()
                assert response.startswith(b"HTTP/1.1 404 ")

    asyncio.run(scenario())


def test_dashboard_validates_and_journals_long_term_reasoning_entries():
    store = Store()
    character = report()
    first = reasoning_entry(1, "Turn one found the target through the map view.")
    character["agent"] = {**agent_activity(), "reasoning": [first]}

    store.put(character)

    detail = store.read("42")
    assert detail["agent"]["reasoning"] == [first]
    reasoning_events = [
        event for event in detail["activity_history"] if event["kind"] == "reasoning"
    ]
    assert len(reasoning_events) == 1
    assert "Turn 1" in reasoning_events[0]["text"]
    assert "diagnosis:" in reasoning_events[0]["text"]
    assert "next test:" in reasoning_events[0]["text"]

    store.put(copy.deepcopy(character))
    assert [
        event for event in store.read("42")["activity_history"] if event["kind"] == "reasoning"
    ] == reasoning_events

    update = copy.deepcopy(character)
    update["agent"]["reasoning"].append(reasoning_entry(2, "The revised route reached a new area."))
    store.put(update)
    reasoning_events = [
        event for event in store.read("42")["activity_history"] if event["kind"] == "reasoning"
    ]
    assert len(reasoning_events) == 2
    assert "Turn 2" in reasoning_events[-1]["text"]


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
        lambda data: data.update(reasoning=[{**reasoning_entry(), "summary": "x" * 601}]),
        lambda data: data.update(reasoning=[{**reasoning_entry(), "turn": True}]),
        lambda data: data.update(reasoning=[{"turn": 1}]),
        lambda data: data.update(reasoning=[reasoning_entry()] * 9),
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


def test_dashboard_proxies_viewer_status_and_attach_requests():
    async def scenario():
        upstream = []

        async def fake_bridge(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
            method, path, _ = head[0].split()
            headers = {
                key.lower(): value.strip()
                for key, _, value in (line.partition(":") for line in head[1:-2])
            }
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            upstream.append((method, path, headers, body))
            if method == "GET":
                status = "200 OK"
                payload = {"agent": "Observer", "status": "attached", "viewer_connected": True}
            elif json.loads(body)["agent"] == "Observer":
                status = "202 Accepted"
                payload = {"agent": "Observer", "guid": "42", "status": "waiting_for_viewer"}
            else:
                status = "404 Not Found"
                payload = {"error": "agent is not in the current dashboard roster"}
            encoded = json.dumps(payload).encode()
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\nConnection: close\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        bridge_server = await asyncio.start_server(fake_bridge, "127.0.0.1", 0)
        dashboard = Dashboard()
        dashboard.viewer_url = f"http://127.0.0.1:{bridge_server.sockets[0].getsockname()[1]}"
        dashboard.viewer_token = "viewer-secret"
        dashboard.store.put(report())
        dashboard_server = await asyncio.start_server(dashboard.handle, "127.0.0.1", 0)
        port = dashboard_server.sockets[0].getsockname()[1]

        async def request(method, path, body=None, extra_headers=()):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            payload = b"" if body is None else json.dumps(body).encode()
            writer.write(
                (
                    f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
                    + "".join(f"{line}\r\n" for line in extra_headers)
                    + "\r\n"
                ).encode()
                + payload
            )
            await writer.drain()
            raw = await reader.read()
            writer.close()
            await writer.wait_closed()
            head, content = raw.split(b"\r\n\r\n", 1)
            return int(head.split()[1]), content

        try:
            code, body = await request("GET", "/api/viewer")
            assert code == 200
            assert json.loads(body) == {
                "agent": "Observer",
                "status": "attached",
                "viewer_connected": True,
                "configured": True,
                "reachable": True,
            }
            assert upstream[-1][0:2] == ("GET", "/api/view")
            assert upstream[-1][2]["authorization"] == "Bearer viewer-secret"

            code, body = await request("POST", "/api/viewer/attach", {"guid": "42"})
            assert code == 202 and json.loads(body)["agent"] == "Observer"
            assert upstream[-1][0:2] == ("POST", "/api/view")
            assert json.loads(upstream[-1][3]) == {"agent": "Observer", "guid": "42"}

            code, _ = await request(
                "POST", "/api/viewer/attach", {"guid": "42"}, ("Origin: http://evil.example",)
            )
            assert code == 403
            before = len(upstream)
            code, _ = await request(
                "POST", "/api/viewer/attach", {"guid": "42"}, ("Origin: http://localhost",)
            )
            assert code == 202 and len(upstream) == before + 1
            code, _ = await request("POST", "/api/viewer/attach", {"guid": "99"})
            assert code == 404 and len(upstream) == before + 1
            code, _ = await request(
                "POST", "/api/viewer/attach", {"agent": "Observer", "guid": "99"}
            )
            assert code == 404

            unconfigured = Dashboard()
            unconfigured.viewer_url = None
            dashboard_server.close()
            await dashboard_server.wait_closed()
            dashboard_server = await asyncio.start_server(unconfigured.handle, "127.0.0.1", 0)
            port = dashboard_server.sockets[0].getsockname()[1]
            code, body = await request("GET", "/api/viewer")
            assert (code, json.loads(body)) == (
                200,
                {"configured": False, "reachable": False},
            )
            code, body = await request("POST", "/api/viewer/attach", {"guid": "42"})
            assert code == 503 and json.loads(body)["error"] == "viewer is not configured"

            unavailable = Dashboard()
            unavailable.viewer_url = "http://127.0.0.1:1"
            unavailable.store.put(report())
            dashboard_server.close()
            await dashboard_server.wait_closed()
            dashboard_server = await asyncio.start_server(unavailable.handle, "127.0.0.1", 0)
            port = dashboard_server.sockets[0].getsockname()[1]
            code, body = await request("GET", "/api/viewer")
            assert (code, json.loads(body)) == (
                200,
                {"configured": True, "reachable": False},
            )
            code, body = await request("POST", "/api/viewer/attach", {"guid": "42"})
            assert code == 503 and json.loads(body)["error"] == "viewer bridge is unavailable"
        finally:
            dashboard_server.close()
            await dashboard_server.wait_closed()
            bridge_server.close()
            await bridge_server.wait_closed()

    asyncio.run(scenario())
