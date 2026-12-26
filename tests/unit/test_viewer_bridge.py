import asyncio
import json
from dataclasses import replace

import pytest

from wowswarm.client.journal import Journal
from wowswarm.client.objects import F, WorldObject
from wowswarm.config import ServerSettings
from wowswarm.viewer.bridge import (
    DEFAULT_CHANNEL,
    TELEMETRY_GRACE,
    ViewerBridge,
    ViewerConfigError,
    ViewerError,
    ViewerSettings,
    _AgentNotFound,
    _AgentUnavailable,
    _HTTPError,
    _RosterUnavailable,
    fetch_roster,
)


class Clock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def settings(**overrides) -> ViewerSettings:
    base = ViewerSettings(
        bridge_account="VIEWERBRIDGE",
        bridge_password="secret",
        bridge_character="ViewerBridge",
        channel=DEFAULT_CHANNEL,
        token="viewer-token",
        bind="127.0.0.1",
        port=0,
        dashboard_url="http://127.0.0.1:8091",
    )
    return replace(base, **overrides)


def bridge(clock: Clock | None = None, **overrides) -> ViewerBridge:
    return ViewerBridge(
        settings(**overrides),
        server_settings=ServerSettings(dashboard_url=None, navigation_url=None),
        clock=clock or Clock(),
    )


def roster(name="Alice", guid="42", map_id=0, stale=False):
    return [{"name": name, "guid": guid, "map": map_id, "stale": stale}]


def channel_event(message: str, channel: str = DEFAULT_CHANNEL) -> dict:
    return {
        "kind": "chat",
        "chat_type": "channel",
        "language": "common",
        "channel": channel,
        "message": message,
    }


def test_viewer_settings_parse_and_validate():
    env = {
        "WOWSWARM_VIEWER_BRIDGE_ACCOUNT": "bridge",
        "WOWSWARM_VIEWER_BRIDGE_PASSWORD": "secret",
        "WOWSWARM_VIEWER_BRIDGE_CHARACTER": "ViewerBridge",
        "WOWSWARM_VIEWER_CHANNEL": "PrivateViewer42",
        "WOWSWARM_VIEWER_TOKEN": "viewer-token",
        "WOWSWARM_VIEWER_BRIDGE_RACE": "orc",
        "WOWSWARM_VIEWER_DASHBOARD_URL": "http://dashboard:8091",
    }
    parsed = ViewerSettings.from_env(env)
    assert parsed.bridge_account == "BRIDGE"
    assert parsed.bridge_character == "ViewerBridge"
    assert parsed.channel == "PrivateViewer42"
    assert parsed.bridge_race == "orc"
    assert parsed.dashboard_url == "http://dashboard:8091"

    for key, value in [
        ("WOWSWARM_VIEWER_BRIDGE_PASSWORD", ""),
        ("WOWSWARM_VIEWER_BRIDGE_CHARACTER", "Bad Name"),
        ("WOWSWARM_VIEWER_CHANNEL", "Bad-Channel"),
        ("WOWSWARM_VIEWER_BRIDGE_RACE", "pandaren"),
        ("WOWSWARM_VIEWER_DASHBOARD_URL", "ftp://dashboard"),
        ("WOWSWARM_VIEWER_PORT", "not-a-port"),
        ("WOWSWARM_VIEWER_TOKEN", "bad token"),
        ("WOWSWARM_VIEWER_TOKEN", "tökén"),
    ]:
        with pytest.raises(ViewerConfigError):
            ViewerSettings.from_env({**env, key: value})


def test_bridge_tracks_attach_map_changes_reconnect_and_timeouts():
    clock = Clock(100.0)
    viewer = bridge(clock)
    viewer._bridge_connected = True
    viewer.observe_roster(roster())

    state = viewer.request_view("alice", "42")
    assert (state["agent"], state["sequence"], state["status"]) == (
        "Alice",
        1,
        "waiting_for_viewer",
    )
    assert viewer.next_command(100.0) is None

    viewer.observe_chat(channel_event("WSV1:HELLO"), now=100.5)
    assert viewer.next_command(100.5) == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:START"), now=100.6)
    assert viewer.status(100.6)["status"] == "attaching"
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK"), now=100.7)
    assert viewer.status(100.7)["status"] == "attached"

    viewer.observe_roster(roster(map_id=389), now=102.0)
    assert viewer.status(102.0)["sequence"] == 2
    assert viewer.next_command(102.0) == "VIEW:2:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:2:OK"), now=102.1)

    viewer.observe_roster(roster(map_id=389, stale=True), now=103.0)
    assert viewer.status(103.0)["status"] == "attached"
    assert viewer.next_command(104.0) is None
    viewer.observe_roster(roster(map_id=389), now=104.1)
    assert viewer.status(104.1)["sequence"] == 2
    assert viewer.next_command(104.1) is None

    viewer.observe_chat(channel_event("WSV1:HELLO"), now=105.0)
    assert viewer.next_command(105.0) == "VIEW:3:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:3:OK"), now=105.1)

    clock.value = 136.0
    assert not viewer.viewer_connected()
    assert viewer.status()["status"] == "waiting_for_viewer"
    viewer.observe_chat(channel_event("WSV1:HEARTBEAT"), now=136.0)
    assert viewer.next_command(136.0) == "VIEW:4:Alice"


def test_attached_camera_detaches_after_sustained_telemetry_loss():
    viewer = bridge()
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.observe_chat(channel_event("WSV1:HELLO"))
    viewer.request_view("Alice")
    assert viewer.next_command() == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK:CAMERA"))

    viewer.observe_roster([], now=101.0)
    deadline = 101.0 + TELEMETRY_GRACE
    viewer.observe_roster(roster(stale=True), now=deadline - 1.0)
    assert viewer.next_command(deadline - 1.0) is None
    assert viewer.next_command(deadline) == "OFFLINE:1:Alice"
    assert viewer.status(deadline)["status"] == "agent_offline"

    viewer.observe_roster(roster(), now=deadline + 1.0)
    assert viewer.next_command(deadline + 1.0) == "VIEW:2:Alice"


def test_bridge_sends_latest_heading_only_to_a_capable_attached_viewer():
    viewer = bridge()
    viewer._bridge_connected = True
    alice = roster()[0]
    alice["position"] = {"o": 0}
    viewer.observe_roster([alice])
    viewer.observe_chat(channel_event("WSV1:HELLO"))
    viewer.request_view("Alice")
    assert viewer.next_command() == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK"))
    assert viewer.next_command() is None
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK:HEADING"))
    assert viewer.next_command(100.0) == "HEADING:1:0"
    viewer.observe_chat(channel_event("WSV1:ACK:1:HEADING"))
    assert viewer.status()["heading_received"]

    alice["position"] = {"o": -1.5707963267948966}
    viewer.observe_roster([alice], now=100.5)
    assert viewer.next_command(100.5) is None
    assert viewer.next_command(101.0) == "HEADING:1:270"
    assert viewer.next_command(102.0) is None

    viewer.observe_chat(channel_event("WSV1:ACK:1:START"), now=102.0)
    assert not viewer.status(102.0)["heading_received"]
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK:HEADING"), now=102.1)
    assert viewer.next_command(102.1) == "HEADING:1:270"

    alice["map"] = 1
    alice["position"] = {"o": float("inf")}
    viewer.observe_roster([alice], now=103.0)
    assert viewer.next_command(103.0) == "VIEW:2:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:2:OK:HEADING"), now=103.1)
    assert viewer.next_command(103.1) is None
    assert not viewer.status(103.1)["heading_received"]


def test_camera_is_bound_to_the_attached_view_and_sends_each_adjustment_once():
    viewer = bridge()
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.observe_chat(channel_event("WSV1:HELLO"))
    viewer.request_view("Alice")
    assert viewer.next_command() == "VIEW:1:Alice"
    request = {"guid": "42", "sequence": 1, "action": "orbit_right"}
    with pytest.raises(_HTTPError, match="no longer attached"):
        viewer.request_camera(request)
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK:CAMERA"))
    with pytest.raises(_HTTPError, match="invalid camera request"):
        viewer.request_camera(request | {"action": "/run custom"})
    assert viewer.request_camera(request) == {"id": 1}
    assert viewer.next_command() == "CAMERA:1:1:orbit_right"
    assert viewer.next_command() is None
    with pytest.raises(_HTTPError, match="still pending"):
        viewer.request_camera(request)
    viewer.observe_chat(channel_event("WSV1:ACK:1:CAMERA:9:OK"))
    assert viewer.status()["camera_command"]["state"] == "sent"
    viewer.observe_chat(channel_event("WSV1:ACK:1:CAMERA:1:OK"))
    assert viewer.status()["camera_command"] == {"id": 1, "state": "applied"}
    viewer.request_camera(request | {"action": "tilt_down"})
    viewer.observe_roster(roster(map_id=1))
    assert viewer.next_command() == "VIEW:2:Alice"
    assert viewer.status()["camera_command"] is None


def test_bridge_retries_offline_detach_until_acknowledged():
    viewer = bridge()
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.observe_chat(channel_event("WSV1:HELLO"))
    viewer.request_view("Alice")
    assert viewer.next_command() == "VIEW:1:Alice"

    viewer.observe_roster([])
    assert viewer.next_command() == "OFFLINE:1:Alice"
    viewer.observe_chat(channel_event("WSV1:HELLO"), now=101.0)
    viewer.observe_chat(channel_event("WSV1:ACK:1:ERR:timeout"), now=102.0)
    assert viewer.next_command(103.0) is None
    assert viewer.next_command(104.0) == "OFFLINE:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:OFFLINE"), now=104.1)
    assert viewer.next_command(109.0) is None

    viewer.observe_roster(roster(map_id=389), now=110.0)
    assert viewer.next_command(110.0) == "VIEW:2:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:OFFLINE"), now=110.1)
    viewer.observe_chat(channel_event("WSV1:ACK:2:OK"), now=110.2)
    assert viewer.status(110.2)["status"] == "attached"


def test_bridge_retries_and_reports_missing_acknowledgement():
    clock = Clock(200.0)
    viewer = bridge(clock)
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.request_view("Alice", "42")
    viewer.observe_chat(channel_event("WSV1:HELLO"), now=200.0)

    assert viewer.next_command(200.0) == "VIEW:1:Alice"
    assert viewer.next_command(201.0) is None
    assert viewer.next_command(204.0) == "VIEW:1:Alice"
    assert viewer.next_command(208.0) == "VIEW:1:Alice"
    assert viewer.next_command(212.0) is None
    assert viewer.status(212.0)["status"] == "failed"
    assert viewer.status(212.0)["error"] == "viewer did not acknowledge"


@pytest.mark.parametrize("detach", ["DETACH", "ACK:1:DETACHED"])
def test_client_detach_cancels_tracking_until_a_new_watch_request(detach):
    viewer = bridge()
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.observe_chat(channel_event("WSV1:HELLO"))
    viewer.request_view("Alice")
    assert viewer.next_command() == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK"))

    viewer.observe_chat(channel_event(f"WSV1:{detach}"))
    viewer.observe_roster(roster(map_id=389))
    viewer.observe_chat(channel_event("WSV1:HELLO"))
    assert viewer.status()["status"] == "idle"
    assert viewer.next_command() is None

    viewer.request_view("Alice")
    assert viewer.next_command() == "VIEW:2:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:DETACHED"))
    viewer.observe_chat(channel_event("WSV1:ACK:2:OK"))
    assert viewer.status()["status"] == "attached"


def test_bridge_allows_a_long_loading_screen_after_the_addon_acknowledges():
    clock = Clock(100.0)
    viewer = bridge(clock)
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.request_view("Alice", "42")
    viewer.observe_chat(channel_event("WSV1:HELLO"), now=100.0)
    assert viewer.next_command(100.0) == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:START"), now=100.1)

    assert viewer.next_command(120.0) is None
    viewer.observe_chat(channel_event("WSV1:HEARTBEAT"), now=140.0)
    assert (viewer.status(140.0)["status"], viewer.status(140.0)["sequence"]) == (
        "attaching",
        1,
    )
    viewer.observe_chat(channel_event("WSV1:ACK:1:OK"), now=140.5)
    assert viewer.status(140.5)["status"] == "attached"


def test_bridge_times_out_an_acknowledged_attach_that_never_finishes():
    clock = Clock(100.0)
    viewer = bridge(clock)
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.request_view("Alice", "42")
    viewer.observe_chat(channel_event("WSV1:HELLO"), now=100.0)
    assert viewer.next_command(100.0) == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:START"), now=100.1)
    viewer.observe_chat(channel_event("WSV1:HEARTBEAT"), now=120.0)
    viewer.observe_chat(channel_event("WSV1:HEARTBEAT"), now=140.0)

    assert viewer.next_command(145.2) is None
    assert viewer.status(145.2)["status"] == "failed"
    assert viewer.status(145.2)["error"] == "viewer timed out while attaching"


def test_bridge_retries_a_recoverable_viewer_timeout_with_a_new_sequence():
    clock = Clock(100.0)
    viewer = bridge(clock)
    viewer._bridge_connected = True
    viewer.observe_roster(roster())
    viewer.request_view("Alice", "42")
    viewer.observe_chat(channel_event("WSV1:HELLO"), now=100.0)
    assert viewer.next_command(100.0) == "VIEW:1:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:1:START"), now=100.1)
    viewer.observe_chat(channel_event("WSV1:ACK:1:ERR:timeout"), now=130.1)

    state = viewer.status(130.1)
    assert (state["status"], state["sequence"], state["error"]) == (
        "queued",
        2,
        "timeout",
    )
    assert viewer.next_command(131.5) is None
    assert viewer.next_command(132.1) == "VIEW:2:Alice"
    viewer.observe_chat(channel_event("WSV1:ACK:2:OK"), now=132.2)
    assert viewer.status(132.2)["status"] == "attached"


def test_bridge_accepts_only_fresh_roster_names_and_matching_guids():
    clock = Clock(100.0)
    viewer = bridge(clock)

    with pytest.raises(_RosterUnavailable):
        viewer.request_view("Alice")
    viewer.observe_roster(roster())
    with pytest.raises(_AgentNotFound):
        viewer.request_view("Nobody")
    with pytest.raises(_AgentNotFound):
        viewer.request_view("Alice", "99")
    with pytest.raises(ValueError):
        viewer.request_view("Alice; .die")
    viewer.observe_roster(roster(stale=True))
    with pytest.raises(_AgentUnavailable):
        viewer.request_view("Alice")
    clock.value = 111.0
    with pytest.raises(_RosterUnavailable):
        viewer.request_view("Alice")


def test_bridge_lists_only_connected_agents_in_chat_sized_pages():
    viewer = bridge()
    names = ["LongerAgent" + letter for letter in "ABCDEFGHIJKLM"]
    rows = [roster(name, str(index))[0] for index, name in enumerate(names, 1)]
    viewer.observe_roster(list(reversed(rows)) + roster("Away", stale=True))

    viewer.observe_chat(channel_event("WSV1:LIST:10:1"))
    assert viewer._roster_reply == "ROSTER:10:1:2:" + ",".join(names[:12])
    assert len("WSV1:" + viewer._roster_reply) < 255
    viewer.observe_chat(channel_event("WSV1:LIST:11:4"))
    assert viewer._roster_reply == "ROSTER:11:2:2:" + names[-1]

    viewer.observe_roster(roster(stale=True))
    viewer.observe_chat(channel_event("WSV1:LIST:12:1"))
    assert viewer._roster_reply == "ROSTER:12:1:1:"
    viewer.observe_chat(channel_event("WSV1:LIST:13:1"), now=111.0)
    assert viewer._roster_reply == "ROSTER:13:0:0:"


class PrepareClient:
    def __init__(self, *, gm: bool) -> None:
        self.guid = 1
        self.race = 1
        self.closed = asyncio.Event()
        self.me = WorldObject(1, "player", {F.PLAYER_FLAGS: 0x8 if gm else 0})
        self.calls = []

    async def say(self, message):
        self.calls.append(("say", message))

    async def sync(self, timeout=10.0):
        self.calls.append(("sync", timeout))

    async def wait_until(self, predicate, timeout=10.0):
        return bool(predicate())

    async def join_channel(self, channel, password="", timeout=5.0):
        self.calls.append(("join", channel))


def test_bridge_preparation_enforces_gm_mode_before_joining_channel():
    async def scenario():
        viewer = bridge()
        normal = PrepareClient(gm=False)
        with pytest.raises(ViewerError):
            await viewer._prepare_client(normal)
        assert normal.calls == [("say", ".gm visible off"), ("sync", 3.0)]

        gm = PrepareClient(gm=True)
        await viewer._prepare_client(gm)
        assert gm.calls == [
            ("say", ".gm visible off"),
            ("sync", 3.0),
            ("join", DEFAULT_CHANNEL),
        ]

    asyncio.run(scenario())


class SessionClient(PrepareClient):
    def __init__(self, viewer: ViewerBridge, channel: str) -> None:
        super().__init__(gm=True)
        self.viewer = viewer
        self.channel = channel
        self.journal = Journal()
        self.sent = []

    async def connect(self):
        self.calls.append(("connect",))

    async def enter_world(self, name, **kwargs):
        self.calls.append(("enter", name, kwargs))

    async def send_channel_message(self, channel, message):
        self.sent.append(message)
        if message == "WSV1:PING":
            self.journal.record(
                "chat",
                chat_type="channel",
                channel=channel,
                language="common",
                message="WSV1:PONG",
            )
        elif message.startswith("WSV1:VIEW:"):
            sequence = message.split(":")[2]
            self.journal.record(
                "chat",
                chat_type="channel",
                channel=channel,
                language="common",
                message=f"WSV1:ACK:{sequence}:OK",
            )

    async def close(self):
        self.calls.append(("close",))


def test_bridge_session_connects_becomes_invisible_and_forwards_view_requests():
    async def scenario():
        viewer = bridge(channel="PrivateViewer")
        viewer.observe_roster(roster())

        created = []

        def factory():
            client = SessionClient(viewer, "PrivateViewer")
            created.append(client)
            return client

        viewer._client_factory = factory
        viewer._bridge_connected = True
        viewer.request_view("Alice", "42")
        stop = asyncio.Event()
        task = asyncio.create_task(viewer._session_loop(stop))
        try:
            assert await asyncio.wait_for(
                _wait_for(
                    lambda: any("VIEW:" in item for item in (created[0].sent if created else []))
                ),
                5,
            )
            assert created[0].sent[0] == "WSV1:PING"
            assert created[0].sent[1] == "WSV1:VIEW:2:Alice"
            assert await asyncio.wait_for(
                _wait_for(lambda: viewer.status()["status"] == "attached"), 5
            )
        finally:
            stop.set()
            await asyncio.wait_for(task, 5)

    asyncio.run(scenario())


async def _wait_for(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.02)
    return True


async def _request(port, method, path, *, body=None, headers=None, content_type="application/json"):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    payload = b"" if body is None else body
    lines = [
        f"{method} {path} HTTP/1.1",
        "Host: localhost",
        f"Content-Length: {len(payload)}",
        f"Content-Type: {content_type}",
        *(headers or []),
    ]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + payload)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    await writer.wait_closed()
    head, content = raw.split(b"\r\n\r\n", 1)
    response_lines = head.decode("ascii").split("\r\n")
    response_headers = {
        key.lower(): value.strip()
        for key, _, value in (line.partition(":") for line in response_lines[1:])
    }
    return int(response_lines[0].split()[1]), response_headers, content


def test_bridge_http_api_authenticates_and_validates_view_requests():
    async def scenario():
        clock = Clock(300.0)
        viewer = bridge(clock)
        viewer.observe_roster(roster())
        server = await viewer.start_http("127.0.0.1", 0)
        port = viewer.bound_port
        try:
            code, headers, body = await _request(port, "GET", "/healthz")
            assert (code, headers["content-type"], body) == (200, "text/plain", b"ok")
            code, headers, _ = await _request(port, "GET", "/api/view")
            assert code == 401 and "bearer" in headers["www-authenticate"].lower()

            auth = ["Authorization: Bearer viewer-token"]
            code, _, body = await _request(port, "GET", "/api/view", headers=auth)
            assert code == 200 and json.loads(body)["status"] == "idle"
            code, _, body = await _request(
                port,
                "POST",
                "/api/view",
                body=json.dumps({"agent": "Alice", "guid": "42"}).encode(),
                headers=auth,
            )
            assert code == 202
            assert json.loads(body)["agent"] == "Alice"

            code, _, body = await _request(
                port,
                "POST",
                "/api/view",
                body=json.dumps({"agent": "Nobody"}).encode(),
                headers=auth,
            )
            assert code == 404 and "roster" in json.loads(body)["error"]

            viewer.observe_roster(roster(stale=True), now=301.0)
            code, _, body = await _request(
                port,
                "POST",
                "/api/view",
                body=json.dumps({"agent": "Alice"}).encode(),
                headers=auth,
            )
            assert code == 409 and "reporting" in json.loads(body)["error"]

            code, _, _ = await _request(
                port,
                "POST",
                "/api/view",
                body=json.dumps({"agent": "Alice", "extra": True}).encode(),
                headers=auth,
            )
            assert code == 400
            code, _, _ = await _request(
                port,
                "POST",
                "/api/view",
                body=b"{}",
                headers=auth,
                content_type="text/plain",
            )
            assert code == 415
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_fetch_roster_reads_the_dashboard_endpoint():
    async def scenario():
        seen = []

        async def handler(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            seen.append(head.splitlines()[0])
            payload = json.dumps(roster()).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            rows = await fetch_roster(f"http://127.0.0.1:{port}")
            assert rows == roster()
            assert seen == ["GET /api/characters HTTP/1.1"]
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())
