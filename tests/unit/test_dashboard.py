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
