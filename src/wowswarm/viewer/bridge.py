"""A headless WoW session that forwards dashboard view requests to a GM client.

The graphical client runs a small addon that watches a private custom chat
channel.  The bridge validates the requested agent against the dashboard's
roster, sends a compact ``WSV1:VIEW:<seq>:<name>`` message, and tracks the
addon's acknowledgement.  It does not render or control the agent's session.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import signal
import sys
import time
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from wowswarm.client.client import CLASSES, GENDERS, RACES, ClientError, HeadlessClient
from wowswarm.client.objects import F
from wowswarm.config import ServerSettings, load_env

MARKER = "WSV1:"
DEFAULT_CHANNEL = "WowSwarmViewer"
DEFAULT_PORT = 8092
DEFAULT_DASHBOARD_URL = "http://127.0.0.1:8091"
MAX_REQUEST_BODY = 4096
MAX_ROSTER_BYTES = 1 << 20
ROSTER_TTL = 10.0
ROSTER_REFRESH = 0.5
VIEWER_TTL = 30.0
ACK_TIMEOUT = 4.0
MAX_SEND_ATTEMPTS = 3
NAME_RE = re.compile(r"^[A-Za-z]{2,12}$")
CHANNEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,30}$")
GUID_RE = re.compile(r"^[1-9][0-9]*$")


class ViewerConfigError(ValueError):
    """The viewer bridge's environment is incomplete or invalid."""


class ViewerError(RuntimeError):
    """The bridge could not prepare or maintain its WoW session."""


class _AgentNotFound(ViewerError):
    pass


class _AgentUnavailable(ViewerError):
    pass


class _RosterUnavailable(ViewerError):
    pass


class _HTTPError(Exception):
    def __init__(self, status: int, message: str, *, authenticate: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.authenticate = authenticate


@dataclass(frozen=True)
class ViewerSettings:
    bridge_account: str
    bridge_password: str
    bridge_character: str
    channel: str = DEFAULT_CHANNEL
    token: str = ""
    bind: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    dashboard_url: str = DEFAULT_DASHBOARD_URL
    bridge_race: str = "human"
    bridge_class: str = "warrior"
    bridge_gender: str = "male"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ViewerSettings:
        env = load_env() if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ViewerConfigError(f"{name} is required")
            return value

        account = required("WOWSWARM_VIEWER_BRIDGE_ACCOUNT").upper()
        password = required("WOWSWARM_VIEWER_BRIDGE_PASSWORD")
        character = required("WOWSWARM_VIEWER_BRIDGE_CHARACTER")
        channel = env.get("WOWSWARM_VIEWER_CHANNEL", DEFAULT_CHANNEL).strip()
        token = env.get("WOWSWARM_VIEWER_TOKEN", "").strip()
        race = env.get("WOWSWARM_VIEWER_BRIDGE_RACE", "human").strip().lower()
        class_ = env.get("WOWSWARM_VIEWER_BRIDGE_CLASS", "warrior").strip().lower()
        gender = env.get("WOWSWARM_VIEWER_BRIDGE_GENDER", "male").strip().lower()
        dashboard_url = (
            env.get("WOWSWARM_VIEWER_DASHBOARD_URL")
            or env.get("WOWSWARM_DASHBOARD_URL")
            or DEFAULT_DASHBOARD_URL
        ).strip()
        try:
            port = int(env.get("WOWSWARM_VIEWER_PORT", str(DEFAULT_PORT)))
        except ValueError as exc:
            raise ViewerConfigError("WOWSWARM_VIEWER_PORT must be an integer") from exc

        if not 1 <= len(account) <= 16 or any(ch.isspace() for ch in account):
            raise ViewerConfigError("bridge account must be 1-16 characters without spaces")
        if not NAME_RE.fullmatch(character):
            raise ViewerConfigError("bridge character must be 2-12 ASCII letters")
        if not CHANNEL_RE.fullmatch(channel):
            raise ViewerConfigError(
                "viewer channel must start with a letter and contain only letters and digits"
            )
        if any(not 33 <= ord(ch) <= 126 for ch in token):
            raise ViewerConfigError(
                "viewer token must use printable ASCII characters without whitespace"
            )
        if race not in RACES:
            raise ViewerConfigError(f"unknown bridge race: {race!r}")
        if class_ not in CLASSES:
            raise ViewerConfigError(f"unknown bridge class: {class_!r}")
        if gender not in GENDERS:
            raise ViewerConfigError(f"unknown bridge gender: {gender!r}")
        if not 0 <= port <= 65535:
            raise ViewerConfigError("WOWSWARM_VIEWER_PORT must be between 0 and 65535")
        endpoint = urlsplit(dashboard_url)
        if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
            raise ViewerConfigError(
                "viewer dashboard URL must be an http:// host without credentials"
            )

        return cls(
            bridge_account=account,
            bridge_password=password,
            bridge_character=character,
            channel=channel,
            token=token,
            bind=env.get("WOWSWARM_VIEWER_BIND_ADDRESS", "127.0.0.1").strip(),
            port=port,
            dashboard_url=dashboard_url.rstrip("/"),
            bridge_race=race,
            bridge_class=class_,
            bridge_gender=gender,
        )


@dataclass
class _ViewState:
    agent: str
    guid: str | None
    map: int | None
    sequence: int
    status: str = "queued"
    online: bool = True
    sent_sequence: int | None = None
    sent_at: float | None = None
    attempts: int = 0
    error: str = ""


def _normalize_guid(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("guid must be a positive integer")
    text = str(value)
    if not GUID_RE.fullmatch(text) or int(text) >= 2**64:
        raise ValueError("guid must be a positive unsigned 64-bit integer")
    return text


def _normalize_roster(rows) -> dict[str, dict]:
    if not isinstance(rows, list):
        raise ValueError("dashboard roster must be a list")
    roster = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        guid = row.get("guid")
        map_id = row.get("map")
        stale = row.get("stale", False)
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            continue
        if not isinstance(guid, str) or not GUID_RE.fullmatch(guid):
            continue
        if type(map_id) is not int or map_id < 0 or type(stale) is not bool:
            continue
        roster[name.lower()] = {
            "name": name,
            "guid": guid,
            "map": map_id,
            "stale": stale,
        }
    return roster


async def fetch_roster(url: str) -> list[dict]:
    """Fetch the dashboard's in-memory character roster."""
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
        raise ValueError("dashboard URL must be an http:// host without credentials")
    path = (endpoint.path.rstrip("/") + "/api/characters") or "/api/characters"
    async with asyncio.timeout(2.0):
        reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port or 80)
        try:
            writer.write(
                (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {endpoint.hostname}\r\n"
                    "Accept: application/json\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            status_line = await reader.readline()
            if not status_line.startswith(b"HTTP/1.1 200 "):
                raise OSError("dashboard rejected the roster request")
            headers = {}
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                key, sep, value = line.decode("ascii").partition(":")
                if not sep:
                    raise OSError("malformed dashboard response header")
                headers[key.lower()] = value.strip()
            length_text = headers.get("content-length")
            if length_text is None or not length_text.isdigit():
                raise OSError("dashboard response has no content length")
            length = int(length_text)
            if length > MAX_ROSTER_BYTES:
                raise OSError("dashboard roster is too large")
            body = await reader.readexactly(length)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
    data = json.loads(body)
    if not isinstance(data, list):
        raise ValueError("dashboard roster is not a list")
    return data


class ViewerBridge:
    """Own one invisible GM WoW session and relay view requests to the addon."""

    def __init__(
        self,
        settings: ViewerSettings,
        *,
        server_settings: ServerSettings | None = None,
        roster_fetcher=fetch_roster,
        client_factory=None,
        clock=time.monotonic,
    ) -> None:
        self.settings = settings
        if server_settings is None:
            server_settings = replace(
                ServerSettings.from_env(), dashboard_url=None, navigation_url=None
            )
        self.server_settings = server_settings
        self._roster_fetcher = roster_fetcher
        self._client_factory = client_factory or self._default_client
        self._clock = clock
        self._roster: dict[str, dict] | None = None
        self._roster_at: float | None = None
        self._roster_error = ""
        self._view: _ViewState | None = None
        self._sequence = 0
        self._bridge_connected = False
        self._viewer_seen_at: float | None = None
        self._http_server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None
        self._active_http = 0

    def _default_client(self) -> HeadlessClient:
        return HeadlessClient(
            self.server_settings,
            self.settings.bridge_account,
            self.settings.bridge_password,
        )

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    @property
    def roster_error(self) -> str:
        return self._roster_error

    def viewer_connected(self, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        return self._viewer_seen_at is not None and now - self._viewer_seen_at <= VIEWER_TTL

    def observe_roster(self, rows: list[dict], now: float | None = None) -> None:
        now = self._clock() if now is None else now
        roster = _normalize_roster(rows)
        self._roster = roster
        self._roster_at = now
        self._roster_error = ""
        view = self._view
        if view is None:
            return
        row = roster.get(view.agent.lower())
        if row is None:
            view.online = False
            return
        view.guid = row["guid"]
        online = not row["stale"]
        if view.map is not None and row["map"] != view.map:
            view.map = row["map"]
            view.online = online
            self._requeue_view()
        elif online and not view.online:
            view.online = True
            self._requeue_view()
        else:
            view.online = online

    def request_view(self, agent: str, guid: str | int | None = None) -> dict:
        now = self._clock()
        if not isinstance(agent, str) or not NAME_RE.fullmatch(agent):
            raise ValueError("agent must be a 2-12 letter character name")
        normalized_guid = _normalize_guid(guid)
        if self._roster is None or self._roster_at is None or now - self._roster_at > ROSTER_TTL:
            raise _RosterUnavailable("dashboard roster is unavailable")
        row = self._roster.get(agent.lower())
        if row is None:
            raise _AgentNotFound("agent is not in the current dashboard roster")
        if normalized_guid is not None and normalized_guid != row["guid"]:
            raise _AgentNotFound("agent name and guid do not match")
        if row["stale"]:
            raise _AgentUnavailable("agent is not currently reporting")
        self._sequence += 1
        self._view = _ViewState(
            agent=row["name"],
            guid=row["guid"],
            map=row["map"],
            sequence=self._sequence,
            online=True,
        )
        return self.status()

    def observe_chat(self, event: dict, now: float | None = None) -> None:
        """Consume bridge-channel messages from the client journal."""
        if event.get("kind") != "chat" or event.get("chat_type") != "channel":
            return
        channel = event.get("channel")
        if isinstance(channel, str) and channel.lower() != self.settings.channel.lower():
            return
        message = event.get("message")
        if not isinstance(message, str) or not message.startswith(MARKER):
            return
        now = self._clock() if now is None else now
        was_online = self.viewer_connected(now)
        self._viewer_seen_at = now
        payload = message[len(MARKER) :]
        if payload in ("HELLO", "HEARTBEAT", "PONG"):
            view = self._view
            should_requeue = False
            if view is not None and view.sent_sequence is not None:
                if payload == "HELLO":
                    should_requeue = view.status != "attaching" or not was_online
                elif payload == "HEARTBEAT":
                    should_requeue = not was_online
            if should_requeue:
                self._requeue_view()
            return
        parts = payload.split(":")
        if len(parts) < 3 or parts[0] != "ACK":
            return
        try:
            sequence = int(parts[1])
        except ValueError:
            return
        state = ":".join(parts[2:])
        view = self._view
        if view is None or sequence != view.sequence or view.status == "failed":
            return
        if state == "START":
            view.status = "attaching"
            view.error = ""
            view.sent_at = now
        elif state == "OK":
            view.status = "attached"
            view.error = ""
            view.sent_at = now
        elif state.startswith("ERR:"):
            view.status = "failed"
            view.error = state[4:][:200] or "viewer failed"

    def next_command(self, now: float | None = None) -> str | None:
        """Return the next private-channel payload to send, if any."""
        now = self._clock() if now is None else now
        view = self._view
        if not self._bridge_connected or not self.viewer_connected(now):
            return None
        if view is None or not view.online or view.status in ("failed", "attached"):
            return None
        message = f"VIEW:{view.sequence}:{view.agent}"
        if view.sent_sequence != view.sequence:
            view.sent_sequence = view.sequence
            view.sent_at = now
            view.attempts = 1
            view.status = "attaching"
            view.error = ""
            return message
        if (
            view.status == "attaching"
            and view.sent_at is not None
            and now - view.sent_at >= ACK_TIMEOUT
        ):
            if view.attempts < MAX_SEND_ATTEMPTS:
                view.attempts += 1
                view.sent_at = now
                return message
            view.status = "failed"
            view.error = "viewer did not acknowledge"
        return None

    def status(self, now: float | None = None) -> dict:
        now = self._clock() if now is None else now
        viewer_connected = self.viewer_connected(now)
        view = self._view
        if view is None:
            return {
                "agent": None,
                "guid": None,
                "sequence": None,
                "map": None,
                "status": "idle",
                "error": "",
                "bridge_connected": self._bridge_connected,
                "viewer_connected": viewer_connected,
            }
        row = self._roster.get(view.agent.lower()) if self._roster is not None else None
        online = row is not None and not row["stale"]
        if not self._bridge_connected:
            status = "bridge_offline"
        elif not online:
            status = "agent_offline"
        elif not viewer_connected:
            status = "waiting_for_viewer"
        else:
            status = view.status
        return {
            "agent": view.agent,
            "guid": view.guid,
            "sequence": view.sequence,
            "map": view.map,
            "status": status,
            "error": view.error,
            "bridge_connected": self._bridge_connected,
            "viewer_connected": viewer_connected,
        }

    def _requeue_view(self) -> None:
        view = self._view
        if view is None:
            return
        self._sequence += 1
        view.sequence = self._sequence
        view.status = "queued"
        view.sent_sequence = None
        view.sent_at = None
        view.attempts = 0
        view.error = ""

    async def _prepare_client(self, client: HeadlessClient) -> None:
        await client.say(".gm visible off")
        await client.sync(timeout=3.0)
        is_gm = await client.wait_until(
            lambda: bool(client.me and client.me.fields.get(F.PLAYER_FLAGS, 0) & 0x8),
            timeout=2.0,
        )
        if not is_gm:
            raise ViewerError("bridge account needs GM level 2 to become invisible")
        await client.join_channel(self.settings.channel)

    async def _session_loop(self, stop: asyncio.Event) -> None:
        retry = 1.0
        last_logged = ""
        while not stop.is_set():
            client = None
            unsubscribe = None
            try:
                client = self._client_factory()
                await client.connect()
                await client.enter_world(
                    self.settings.bridge_character,
                    race=self.settings.bridge_race,
                    class_=self.settings.bridge_class,
                    gender=self.settings.bridge_gender,
                )
                unsubscribe = client.journal.subscribe(self.observe_chat)
                await self._prepare_client(client)
                self._bridge_connected = True
                if self._view is not None:
                    self._requeue_view()
                await client.send_channel_message(self.settings.channel, f"{MARKER}PING")
                retry = 1.0
                last_logged = ""
                print(
                    f"viewer bridge connected as {self.settings.bridge_character} "
                    f"on {self.settings.channel}",
                    file=sys.stderr,
                    flush=True,
                )
                while not stop.is_set() and not client.closed.is_set():
                    command = self.next_command()
                    if command is not None:
                        await client.send_channel_message(
                            self.settings.channel, f"{MARKER}{command}"
                        )
                    await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise
            except (
                ClientError,
                ViewerError,
                OSError,
                TimeoutError,
                ValueError,
                asyncio.IncompleteReadError,
            ) as exc:
                message = f"viewer bridge session failed: {type(exc).__name__}: {exc}"
                if message != last_logged:
                    print(message, file=sys.stderr, flush=True)
                    last_logged = message
            finally:
                self._bridge_connected = False
                if unsubscribe is not None:
                    unsubscribe()
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
            if not stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=retry)
                retry = min(retry * 2, 30.0)

    async def _roster_loop(self, stop: asyncio.Event) -> None:
        last_error = ""
        while not stop.is_set():
            try:
                rows = await self._roster_fetcher(self.settings.dashboard_url)
                self.observe_roster(rows)
                last_error = ""
            except (OSError, TimeoutError, ValueError, asyncio.IncompleteReadError) as exc:
                self._roster_error = f"{type(exc).__name__}: {exc}"
                if self._roster_error != last_error:
                    print(
                        f"viewer bridge roster refresh failed: {self._roster_error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_error = self._roster_error
            await asyncio.sleep(ROSTER_REFRESH)

    async def start_http(
        self, host: str | None = None, port: int | None = None
    ) -> asyncio.AbstractServer:
        host = self.settings.bind if host is None else host
        port = self.settings.port if port is None else port
        self._http_server = await asyncio.start_server(self.handle_http, host, port, limit=8192)
        self._bound_port = self._http_server.sockets[0].getsockname()[1]
        return self._http_server

    async def serve(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        server = await self.start_http()
        tasks = [
            asyncio.create_task(self._roster_loop(stop), name="viewer-roster"),
            asyncio.create_task(self._session_loop(stop), name="viewer-session"),
        ]
        print(
            f"viewer bridge listening on {self.settings.bind}:{self._bound_port} "
            f"(channel {self.settings.channel})",
            file=sys.stderr,
            flush=True,
        )
        try:
            await stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            server.close()
            await server.wait_closed()

    async def handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active_http >= 16:
            writer.close()
            return
        self._active_http += 1
        try:
            async with asyncio.timeout(4.5):
                try:
                    status, body, headers = await self._route(reader)
                except _HTTPError as exc:
                    status = exc.status
                    body = json.dumps({"error": exc.message}).encode()
                    headers = {
                        "Content-Type": "application/json",
                        **(
                            {"WWW-Authenticate": 'Bearer realm="viewer"'}
                            if exc.authenticate
                            else {}
                        ),
                    }
                except (ValueError, KeyError, UnicodeError, asyncio.LimitOverrunError):
                    status = 400
                    body = json.dumps({"error": "invalid request"}).encode()
                    headers = {"Content-Type": "application/json"}
                mime = headers.pop("Content-Type", "application/json")
                extra = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
                writer.write(
                    (
                        f"HTTP/1.1 {status} Response\r\n"
                        f"Content-Type: {mime}\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        "Connection: close\r\n"
                        "Cache-Control: no-store\r\n"
                        "X-Content-Type-Options: nosniff\r\n"
                        f"{extra}\r\n"
                    ).encode()
                    + body
                )
                await writer.drain()
        except (TimeoutError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self._active_http -= 1
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _route(self, reader: asyncio.StreamReader) -> tuple[int, bytes, dict]:
        raw = await reader.readuntil(b"\r\n\r\n")
        lines = raw.decode("ascii").split("\r\n")
        method, path, version = lines[0].split()
        if version != "HTTP/1.1":
            raise _HTTPError(400, "unsupported HTTP version")
        headers = {}
        for line in lines[1:-2]:
            key, sep, value = line.partition(":")
            if not sep:
                raise _HTTPError(400, "malformed header")
            key = key.lower()
            if key in headers:
                raise _HTTPError(400, "duplicate header")
            headers[key] = value.strip()
        if "transfer-encoding" in headers:
            raise _HTTPError(400, "chunked requests are unsupported")

        if method == "GET" and path == "/healthz":
            return 200, b"ok", {"Content-Type": "text/plain"}
        if path != "/api/view":
            raise _HTTPError(404, "not found")
        self._authorize(headers)
        if method == "GET":
            return 200, json.dumps(self.status()).encode(), {}
        if method != "POST":
            raise _HTTPError(404, "not found")
        if headers.get("content-type") != "application/json":
            raise _HTTPError(415, "expected application/json")
        length_text = headers.get("content-length", "")
        if not length_text.isdigit():
            raise _HTTPError(400, "invalid content length")
        length = int(length_text)
        if not 0 < length <= MAX_REQUEST_BODY:
            raise _HTTPError(413, "request body is empty or too large")
        payload = json.loads(await reader.readexactly(length))
        if not isinstance(payload, dict) or set(payload) - {"agent", "guid"}:
            raise _HTTPError(400, "expected a JSON object with agent and optional guid")
        try:
            state = self.request_view(payload.get("agent"), payload.get("guid"))
        except _AgentNotFound as exc:
            raise _HTTPError(404, str(exc)) from exc
        except _AgentUnavailable as exc:
            raise _HTTPError(409, str(exc)) from exc
        except _RosterUnavailable as exc:
            raise _HTTPError(503, str(exc)) from exc
        return 202, json.dumps(state).encode(), {}

    def _authorize(self, headers: dict[str, str]) -> None:
        if not self.settings.token:
            return
        scheme, sep, value = headers.get("authorization", "").partition(" ")
        if (
            scheme.lower() != "bearer"
            or not sep
            or not secrets.compare_digest(value, self.settings.token)
        ):
            raise _HTTPError(401, "missing or invalid bearer token", authenticate=True)


async def _serve(settings: ViewerSettings, server_settings: ServerSettings) -> None:
    bridge = ViewerBridge(settings, server_settings=server_settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    await bridge.serve(stop)


async def run_viewer(env: dict[str, str] | None = None) -> None:
    env = load_env() if env is None else env
    settings = ViewerSettings.from_env(env)
    server_settings = replace(ServerSettings.from_env(env), dashboard_url=None, navigation_url=None)
    await _serve(settings, server_settings)


def main() -> int:
    try:
        asyncio.run(run_viewer())
    except ViewerConfigError as exc:
        print(f"viewer configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0
