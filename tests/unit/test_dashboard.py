import asyncio
import base64
import copy
import json

import pytest

from wowswarm.dashboard.live import LiveStream
from wowswarm.dashboard.server import Dashboard, Store, validate_lifecycle


def test_live_stream_routes_allow_only_same_origin_playback(monkeypatch):
    async def request(app, method, path, site="same-origin"):
        reader = asyncio.StreamReader()
        headers = f"Host: localhost\r\nSec-Fetch-Site: {site}"
        reader.feed_data(f"{method} {path} HTTP/1.1\r\n{headers}\r\n\r\n".encode())
        return await app.route(reader)

    async def scenario():
        monkeypatch.delenv("WOWSWARM_LIVE_URL", raising=False)
        assert (await request(Dashboard(), "GET", "/live/index.m3u8"))[0] == 404
        monkeypatch.setenv("WOWSWARM_LIVE_URL", "http://viewer-stream:8888")
        app = Dashboard()
        fetched = []

        def fetch(asset):
            fetched.append(asset)
            return 200, b"#EXTM3U"

        monkeypatch.setattr(app.live, "_fetch", fetch)
        assert json.loads((await request(app, "GET", "/api/viewer"))[2])["live_stream"]
        assert (await request(app, "POST", "/live/index.m3u8"))[0] == 404
        assert (await request(app, "GET", "/live/../index.m3u8"))[0] == 404
        assert (await request(app, "GET", "/live/index.m3u8", "cross-site"))[0] == 403
        assert (await request(app, "GET", "/live/video.mp4?session=id&pass=test"))[0] == 404
        assert not fetched
        assert await request(app, "GET", "/live/index.m3u8") == (
            200,
            "application/vnd.apple.mpegurl",
            b"#EXTM3U",
        )
        assert (await request(app, "GET", "/live/video.mp4?session=test-id"))[0] == 200
        assert fetched == ["index.m3u8?cookieCheck=1", "video.mp4?session=test-id"]

    asyncio.run(scenario())


def test_last_conversation_is_per_character_and_survives_pending_question():
    store = Store()
    store.put(report())
    store.put(report("43"))
    answer = dict(question="Where?", answer="North", received=10, expires=15)
    store.put_lifecycle("42", dict(correspondence=answer))
    store.put_lifecycle("42", {})
    store.put_lifecycle("42", dict(correspondence=dict(question="How far?")))
    store.put_lifecycle("43", {})
    first = store.read("42")["lifecycle"]
    assert first["last_conversation"] == answer
    assert first["correspondence"]["question"] == "How far?"
    assert "last_conversation" not in store.read("43")["lifecycle"]
    newer = dict(answer, received=12, answer="20 yards")
    store.put_lifecycle("42", dict(correspondence=newer))
    store.put_lifecycle("42", dict(correspondence=answer))
    assert store.read("42")["lifecycle"]["last_conversation"] == newer


def test_local_search_report_retains_viewpoint_and_observed_outcome():
    waypoint = {
        "target": "Scout",
        "source": "local",
        "status": "done",
        "result": "Search target is now observed.",
        "north": 1125,
        "west": -75,
        "cell": [3, 4],
        "waypoint_reached": False,
        "target_seen": True,
    }
    lifecycle = validate_lifecycle(
        {
            "search_map": {
                "next_waypoint_source": "local",
                "local_map": {"cell_yards": 25, "rows": ["G?@"]},
                "guesses": [waypoint],
            }
        }
    )

    assert lifecycle["search_map"]["source"] == "local"
    assert lifecycle["search_map"]["guesses"] == [waypoint]


def test_map_search_keeps_exact_image_with_matching_proposal():
    async def scenario():
        app = Dashboard()
        app.store.put(report())
        jpeg = b"\xff\xd8test-jpeg\xff\xd9"
        image = {
            "id": "123",
            "target": "Marshal McBride",
            "phase": "proposed",
            "bounds": {
                "north_top_yards": 100,
                "north_bottom_yards": -100,
                "west_left_yards": 100,
                "west_right_yards": -100,
            },
            "point": {"waypoint": 2, "route": "road", "north": 25, "west": -35},
            "jpeg": base64.b64encode(jpeg).decode("ascii"),
        }

        async def request(method, path, data=None):
            reader = asyncio.StreamReader()
            body = json.dumps(data).encode() if data is not None else b""
            reader.feed_data(
                f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            return await app.route(reader)

        assert (await request("POST", "/api/search-preview", {"guid": "42", "preview": image}))[
            0
        ] == 204
        metadata = json.loads((await request("GET", "/api/characters/42"))[2])["search_preview"]
        assert metadata["point"] == image["point"]
        assert "jpeg" not in metadata
        assert (await request("GET", "/api/characters/42/submitted-map?id=123")) == (
            200,
            "image/jpeg",
            jpeg,
        )
        assert (await request("GET", "/api/characters/42/submitted-map?id=122"))[0] == 404

    asyncio.run(scenario())


def test_live_segment_size_matches_relay_limit(monkeypatch):
    from unittest.mock import MagicMock

    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    monkeypatch.setattr("http.client.HTTPConnection", lambda *args, **kwargs: connection)
    stream = LiveStream("http://viewer-stream:8888")
    limit = 4 << 20
    response.read.return_value = b"x" * limit
    assert stream._fetch("segment.mp4") == (200, response.read.return_value)
    response.read.assert_called_once_with(limit + 1)
    response.read.return_value += b"x"
    assert stream._fetch("segment.mp4")[0] == 502
    assert connection.close.call_count == 2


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


def runtime_journal():
    return [
        {"seq": 1, "t": 100.25, "kind": "chat", "text": "Mira [say]: Meet at the gate"},
        {"seq": 2, "t": 101.5, "kind": "quest_accepted", "text": "quest accepted: quest_id=790"},
    ]


def runtime_llm():
    return {
        "active": None,
        "recent": [
            {
                "id": 3,
                "kind": "planner",
                "model": "qwen2.5:14b",
                "status": "completed",
                "input": "goal and observations",
                "text": '{"action":"accept","quest":790,"reason":"take the offer"}',
                "duration_seconds": 1.25,
                "prompt_tokens": 821,
                "completion_tokens": 16,
                "finish_reason": "stop",
                "error": "",
                "started_at": 101.0,
                "updated_at": 102.25,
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


def test_inventory_is_validated_and_only_sent_in_character_detail():
    store = Store()
    character = report()
    character["inventory"] = inventory()

    store.put(character)

    assert store.read("42")["inventory"] == inventory()
    assert "inventory" not in store.read()[0]


def test_legacy_agent_and_inference_payloads_are_not_retained():
    store = Store()
    character = report()
    character["agent"] = {"goal": "Old controller payload", "phase": "running_policy"}
    character["inference"] = {"active": {"text": "old stream"}, "recent": []}

    store.put(character)

    detail = store.read("42")
    assert "agent" not in detail
    assert "inference" not in detail
    assert "activity_history" not in detail
    roster = store.read()[0]
    assert "agent" not in roster and "inference" not in roster


def test_runtime_journal_and_llm_feed_are_validated_and_only_sent_in_detail():
    store = Store()
    character = report()
    character["journal"] = runtime_journal()
    character["llm"] = runtime_llm()

    store.put(character)

    detail = store.read("42")
    assert detail["journal"] == runtime_journal()
    assert detail["llm"] == runtime_llm()
    roster = store.read()[0]
    assert "journal" not in roster and "llm" not in roster


def test_learning_lesson_is_bounded_and_only_visible_in_character_detail():
    store = Store()
    character = report()
    character["learning"] = {
        "role": "experienced",
        "quest": "Lost Necklace",
        "status": "running",
        "lesson": {
            "source": "A Threat Within",
            "when": "A quest has an unfamiliar recipient.",
            "strategy": "Check the quest objective and the current dialog separately.",
            "evidence": [{"step": 2, "summary": "turn_in · rewarded"}],
        },
    }
    store.put(character)
    assert store.read("42")["learning"] == character["learning"]
    assert "learning" not in store.read()[0]

    character["learning"]["lesson"]["evidence"][0]["summary"] = "x" * 241
    with pytest.raises(ValueError, match="invalid learning evidence"):
        store.put(character)


def test_llm_history_retains_outcomes_and_paginates_multiple_sessions():
    store = Store()
    character = report()
    call = runtime_llm()["recent"][0]
    for index in range(24):
        character["llm"] = {
            "active": None,
            "recent": [
                {
                    **call,
                    "id": 1,
                    "started_at": float(index),
                    "updated_at": float(index + 1),
                    "text": '{"action":"scout","target":"Goldshire"}',
                    "action_result": {
                        "status": "needs_replan" if index == 0 else "done",
                        "reason": "no_nearby_road" if index == 0 else "arrived",
                    },
                }
            ],
        }
        store.put(character)

    first = store.read_llm_history("42", search="goldshire", outcome="all", before=None)
    assert len(first["calls"]) == 20
    timestamp, call_id = first["next_before"].split(",")
    second = store.read_llm_history(
        "42", search="goldshire", outcome="all", before=(float(timestamp), int(call_id))
    )
    assert [row["started_at"] for row in second["calls"]] == [3.0, 2.0, 1.0, 0.0]
    failed = store.read_llm_history(
        "42", search="scout no_nearby_road", outcome="failed", before=None
    )
    assert [row["started_at"] for row in failed["calls"]] == [0.0]
    assert store.read_llm_history("43", search="", outcome="all", before=None)["calls"] == []


@pytest.mark.parametrize(
    "key,value",
    [
        ("journal", [{}]),
        ("journal", [{"seq": 0, "t": 1.0, "kind": "chat", "text": "bad"}]),
        ("journal", [{"seq": 1, "t": 1.0, "kind": "chat", "text": "x" * 241}]),
        ("journal", [{"seq": 1, "t": 1.0, "kind": "chat", "text": "bad"}] * 51),
        ("llm", {"active": None}),
        ("llm", {"active": None, "recent": [{"id": 1}]}),
        (
            "llm",
            {
                "active": None,
                "recent": [runtime_llm()["recent"][0]] * 5,
            },
        ),
        (
            "llm",
            {
                "active": None,
                "recent": [{**runtime_llm()["recent"][0], "input": "x" * 4001}],
            },
        ),
    ],
)
def test_invalid_runtime_telemetry_does_not_replace_last_good_state(key, value):
    store = Store()
    good = report()
    good["journal"] = runtime_journal()
    good["llm"] = runtime_llm()
    store.put(good)
    bad = copy.deepcopy(good)
    bad[key] = value

    with pytest.raises(ValueError):
        store.put(bad)

    assert store.read("42")["journal"] == runtime_journal()
    assert store.read("42")["llm"] == runtime_llm()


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
    (tmp_path / "abilities.json").write_text(
        json.dumps({"Shield Rank 1": "boots.png", "Untrusted": "../outside.png"})
    )
    monkeypatch.setenv("WOWSWARM_DASHBOARD_ICON_DIR", str(tmp_path))
    app = Dashboard()
    assert app.ability_icons == {"Shield Rank 1": "boots.png"}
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

            for path in (
                "/api/item-icons/124",
                "/api/item-icons/126",
                "/api/item-icons/999",
                "/api/ability-icons/Untrusted",
                "/api/ability-icons/boots.png",
                "/api/ability-icons/Shield%20Rank%202",
            ):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
                await writer.drain()
                response = await reader.read()
                writer.close()
                await writer.wait_closed()
                assert response.startswith(b"HTTP/1.1 404 ")

    asyncio.run(scenario())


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
            code, body = await request(
                "POST",
                "/api/viewer/attach",
                {"guid": "42"},
                ("Origin: https://dashboard.example", "Sec-Fetch-Site: same-origin"),
            )
            assert code == 202 and json.loads(body)["agent"] == "Observer"
            before = len(upstream)
            for fetch_site in ("same-site", "cross-site"):
                code, body = await request(
                    "POST",
                    "/api/viewer/attach",
                    {"guid": "42"},
                    ("Origin: http://localhost", f"Sec-Fetch-Site: {fetch_site}"),
                )
                assert code == 403 and json.loads(body)["error"]
            code, _ = await request("POST", "/api/viewer/attach", {"guid": "99"})
            assert code == 404 and len(upstream) == before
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
