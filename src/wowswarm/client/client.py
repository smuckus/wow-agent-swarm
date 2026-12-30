"""A headless 1.12.1 game client: one account, one character (REQUIREMENTS.md R3).

It knows only what the server sends it (R4): the objects around it, chat it
hears, and the results of its own actions. All of that goes into its journal.

    client = HeadlessClient(settings, "ACCOUNT", "password", journal_path=...)
    await client.connect()
    await client.enter_world("Name")   # creates the character if needed
    await client.say("Hello")
    await client.move_to(x, y, z)
    client.nearby(30)
    await client.logout()
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import itertools
import math
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.auction import AuctionMixin
from wowswarm.client.auras import AURA_FIELDS, AuraMixin
from wowswarm.client.auth import LoginSession, login
from wowswarm.client.binding import BindingMixin
from wowswarm.client.cooldowns import CooldownMixin
from wowswarm.client.factions import (
    Reputation,
    combat_target_blocker,
    compass_bearing,
    faction_catalog,
)
from wowswarm.client.flight import FlightMixin
from wowswarm.client.gameplay import GameplayMixin, guid_text
from wowswarm.client.items import ItemMixin
from wowswarm.client.journal import Journal
from wowswarm.client.mail import MailMixin
from wowswarm.client.objects import (
    WORLD_KINDS,
    ObjectManager,
    Position,
    Spline,
    WorldObject,
    position_from_block,
)
from wowswarm.client.party import PartyMixin
from wowswarm.client.perception import PlayerPerception, interaction_blocker
from wowswarm.client.portals import PortalMixin
from wowswarm.client.professions import ProfessionMixin
from wowswarm.client.quests import QuestMixin, questgiver_marker
from wowswarm.client.readable import ReadableMixin
from wowswarm.client.social import SocialMixin
from wowswarm.client.talents import TalentMixin
from wowswarm.client.trainer import TrainerMixin
from wowswarm.client.transports import TransportMixin
from wowswarm.client.travel_graph import TravelKnowledgeMixin
from wowswarm.client.world import Packet, WorldConnection
from wowswarm.config import ServerSettings
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.roads import (
    DEFAULT_ON_ROAD_DISTANCE,
    DEFAULT_ROAD_VIEW_RADIUS,
    RoadBook,
    RoadContinuation,
    road_progress,
)
from wowswarm.terrain_water import DEEP_WATER_ROUTE, TerrainWater

RoutePoints = list[tuple[float, float, float]]
RouteGuard = Callable[[RoutePoints], str | None]
RouteStart = Callable[[RoutePoints], None]
_route_guard: ContextVar[tuple[RouteGuard | None, RouteStart | None]] = ContextVar(
    "route_guard", default=(None, None)
)


@contextlib.contextmanager
def guard_route(check: RouteGuard, *, on_start: RouteStart | None = None):
    """Inspect remaining movement and observe a leg once the initial check accepts it."""
    outer_check, outer_start = _route_guard.get()

    def inspect(points):
        return (outer_check and outer_check(points)) or check(points)

    def started(points):
        if outer_start:
            outer_start(points)
        if on_start:
            on_start(points)

    token = _route_guard.set((inspect, started if on_start or outer_start else None))
    try:
        yield
    finally:
        _route_guard.reset(token)


RACES = {m.name.lower(): m.value for m in wm.Race}
CLASSES = {m.name.lower(): m.value for m in wm.Class}
GENDERS = {"male": 0, "female": 1}


def _guid_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text, 16) if text.lower().startswith("0x") else int(text)
        except ValueError:
            return None
    return None


PING_INTERVAL_S = 30.0
HEARTBEAT_INTERVAL_S = 0.5
MOVEMENT_SETTLE_S = 1.0  # see _let_movement_land
CINEMATIC_SKIP_DELAY_S = 1.5  # a player can press Escape after a moment
TURN_THRESHOLD = math.radians(3)  # smaller heading changes along a path are not turns
ROAD_WAYPOINT_YARDS = 75.0  # pathfinding legs along a prebaked road
FOLLOW_ROAD_CHECKPOINT_YARDS = 25.0
ROAD_ARRIVAL_YARDS = 5.0  # an innkeeper/building target may sit just off the mesh


def _angle_between(a: float, b: float) -> float:
    d = abs(a - b) % (2 * math.pi)
    return min(d, 2 * math.pi - d)


def _limit_polyline(
    points: list[tuple[float, float, float]], max_yards: float
) -> tuple[list[tuple[float, float, float]], float]:
    """Trim a route to at most ``max_yards`` of horizontal travel."""
    total = sum(math.dist(a[:2], b[:2]) for a, b in itertools.pairwise(points))
    if total <= max_yards + 0.5:
        return list(points), total
    limited = [points[0]]
    travelled = 0.0
    for a, b in itertools.pairwise(points):
        segment = math.dist(a[:2], b[:2])
        if segment <= 0:
            continue
        if travelled + segment >= max_yards:
            fraction = min(1.0, max(0.0, (max_yards - travelled) / segment))
            limited.append(tuple(a[index] + (b[index] - a[index]) * fraction for index in range(3)))
            break
        limited.append(b)
        travelled += segment
    return limited, total


def _road_waypoints(
    points: list[list[float]] | list[tuple[float, float]],
    spacing: float,
) -> list[tuple[float, float]]:
    """Sample a 2D road polyline into pathfinding waypoints."""
    clean: list[tuple[float, float]] = []
    for point in points:
        xy = (float(point[0]), float(point[1]))
        if not clean or math.dist(clean[-1], xy) > 0.05:
            clean.append(xy)
    if len(clean) <= 1:
        return clean
    cumulative = [0.0]
    for a, b in itertools.pairwise(clean):
        cumulative.append(cumulative[-1] + math.dist(a, b))
    total = cumulative[-1]
    if total <= spacing:
        return [clean[0], clean[-1]]
    waypoints: list[tuple[float, float]] = []
    distance = 0.0
    segment = 0
    while distance < total - 1e-6:
        while segment < len(clean) - 2 and cumulative[segment + 1] < distance:
            segment += 1
        start = cumulative[segment]
        end = cumulative[segment + 1]
        fraction = 0.0 if end <= start else (distance - start) / (end - start)
        a, b = clean[segment], clean[segment + 1]
        waypoints.append((a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction))
        distance += spacing
    if not waypoints or math.dist(waypoints[-1], clean[-1]) > 0.05:
        waypoints.append(clean[-1])
    else:
        waypoints[-1] = clean[-1]
    return waypoints


DEFAULT_RUN_SPEED = 7.0


class ClientError(Exception):
    pass


class HeadlessClient(
    GameplayMixin,
    AuraMixin,
    CooldownMixin,
    SocialMixin,
    QuestMixin,
    ReadableMixin,
    ProfessionMixin,
    PortalMixin,
    TransportMixin,
    MailMixin,
    PartyMixin,
    ItemMixin,
    TrainerMixin,
    BindingMixin,
    TalentMixin,
    AuctionMixin,
    FlightMixin,
    TravelKnowledgeMixin,
):
    def __init__(
        self,
        settings: ServerSettings,
        account: str,
        password: str,
        journal_path: str | Path | None = None,
        travel_knowledge_path: str | Path | None = None,
    ) -> None:
        self.settings = settings
        self.account = account
        self.password = password
        self.journal = Journal(journal_path)
        self._init_travel_graph(travel_knowledge_path)
        self.navigator = Navigator(settings.navigation_url) if settings.navigation_url else None
        self.terrain_water = (
            TerrainWater(settings.data_dir)
            if settings.avoid_deep_water and settings.data_dir
            else None
        )
        self.road_book = RoadBook(settings.data_dir)
        self._road_continuation: RoadContinuation | None = None
        self._blocked_road: tuple[int, float, Position, int | None] | None = None
        self.perception = PlayerPerception(self)
        self.objects = ObjectManager(self.perception)

        self.session: LoginSession | None = None
        self.conn: WorldConnection | None = None
        self.character: wm.Character | None = None
        self.guid: int | None = None
        self.map_id: int | None = None
        self.position: Position | None = None
        self.run_speed = DEFAULT_RUN_SPEED
        self._forced_movement_flags = 0
        self._movement_flags = 0
        self.race: int = 1
        self.reputation = Reputation(faction_catalog(settings.data_dir), 1, 1)

        self._tasks: list[asyncio.Task] = []
        self._cinematic: asyncio.Task | None = None
        self._last_movement_at = -math.inf  # time.monotonic() of the last movement message
        self._last_combat_action_at = -math.inf
        self._waiters: list[tuple[Callable[[Packet], bool], asyncio.Future]] = []
        self._creature_names: dict[int, str] = {}
        self._gameobject_names: dict[int, str] = {}
        self._player_names: dict[int, str] = {}
        self._pending_queries: set[tuple[str, int]] = set()
        self._carried_self_fields: dict[int, int] | None = None
        self._ping_seq = 0
        self._moving = asyncio.Lock()
        self._move_interrupted = False
        self._speed_changed = asyncio.Event()
        self.closed = asyncio.Event()
        self._init_gameplay()
        self._reset_aura_observations()
        self._reset_cooldowns()
        self._reset_trade()
        self._init_items()
        self._init_quests()
        self._init_readable()
        self._init_professions()
        self._init_portals()
        self._init_transports()
        self._init_mail()
        self._init_party()
        self._reset_trainer_observations()
        self._reset_binding_observations()
        self._reset_auction_observations()
        self._reset_flight_observations()

    # ---------------------------------------------------------------- connection

    def _ms(self) -> int:
        # Like the real client's GetTickCount: milliseconds since the machine started,
        # wrapping at 32 bits. Never 0, which the server's movement checks reject.
        return int(time.monotonic() * 1000) & 0xFFFFFFFF or 1

    async def connect(self) -> None:
        # A failed/aborted login can leave the socket and closed flag behind; make
        # reconnect attempts reuse the same client cleanly.
        self.journal.reopen()
        self.closed.clear()
        s = self.settings
        self.session = await login(
            s.host, s.realmd_port, self.account, self.password, client_dir=s.client_dir
        )
        if not self.session.realms:
            raise ClientError("the login server lists no realms")
        host, port = self.session.realms[0].host_port
        # The realm list gives the address clients outside Docker use; keep our host.
        self.conn = await WorldConnection.open(s.world_host_for(host), port, self.session)
        self.journal.record("connected", account=self.session.username)

    async def _request(
        self, opcode: int, body: bytes, reply: Callable[[Packet], bool], timeout: float = 10.0
    ) -> Packet:
        """Send a message and wait for the first reply that matches (before the world loop
        runs, packets are read here; afterwards the loop hands them over)."""
        assert self.conn is not None
        # Register before drain yields: an immediate server reply must not be lost.
        if self._tasks:
            future = asyncio.get_running_loop().create_future()
            entry = (reply, future)
            self._waiters.append(entry)
            try:
                self.conn.send(opcode, body)
                await self.conn.drain()
                return await asyncio.wait_for(future, timeout)
            finally:
                if entry in self._waiters:
                    self._waiters.remove(entry)
        self.conn.send(opcode, body)
        await self.conn.drain()
        deadline = time.monotonic() + timeout
        while True:
            packet = await asyncio.wait_for(self.conn.recv(), max(0.1, deadline - time.monotonic()))
            if reply(packet):
                return packet

    async def characters(self) -> list[wm.Character]:
        p = await self._request(
            packets.CMSG_CHAR_ENUM,
            b"",
            lambda p: p.name == "SMSG_CHAR_ENUM",
            timeout=30.0,
        )
        if p.message is None:
            raise ClientError(f"could not parse SMSG_CHAR_ENUM: {p.error or 'no message data'}")
        return list(p.message.characters)

    async def create_character(
        self, name: str, race: str = "human", class_: str = "warrior", gender: str = "male"
    ) -> None:
        await self.characters()  # the server only allows creation after a listing
        p = await self._request(
            packets.CMSG_CHAR_CREATE,
            packets.char_create(name, RACES[race], CLASSES[class_], GENDERS[gender]),
            lambda p: p.name == "SMSG_CHAR_CREATE",
            timeout=30.0,
        )
        result = p.message.result
        if result != wm.WorldResult.CHAR_CREATE_SUCCESS:
            raise ClientError(f"could not create {name}: {result.name}")
        self.journal.record("character_created", name=name, race=race, class_=class_)

    async def enter_world(
        self, name: str, race: str = "human", class_: str = "warrior", gender: str = "male"
    ) -> None:
        """Log in as `name`, creating the character first if the account lacks it."""
        chars = {c.name: c for c in await self.characters()}
        if name not in chars:
            await self.create_character(name, race, class_, gender)
            chars = {c.name: c for c in await self.characters()}
        self.character = chars[name]
        self.guid = self.character.guid
        self.race = self.character.race.value
        self.reputation = Reputation(
            faction_catalog(self.settings.data_dir), self.race, self.character.class_type.value
        )
        self._player_names[self.guid] = name

        assert self.conn is not None
        self.perception.online = True
        self.conn.send(packets.CMSG_PLAYER_LOGIN, packets.guid_body(self.guid))
        await self.conn.drain()
        while True:
            packet = await asyncio.wait_for(self.conn.recv(), 60)
            if packet.name == "SMSG_LOGIN_VERIFY_WORLD":
                m = packet.message
                self.map_id = m.map.value
                self.position = Position(m.position.x, m.position.y, m.position.z, m.orientation)
                self._sync_area_triggers(reset=True)
                self._travel_track_position()
                break
            if packet.name == "SMSG_CHARACTER_LOGIN_FAILED":
                raise ClientError(f"login as {name} failed")
            self._dispatch(packet)
        self.journal.record(
            "entered_world",
            character=name,
            guid=guid_text(self.guid),
            map=self.map_id,
            position=self.position.rounded(),
        )
        self._tasks = [
            asyncio.create_task(self._read_loop(), name="read"),
            asyncio.create_task(self._ping_loop(), name="ping"),
        ]
        # Let the initial burst of object updates arrive, then take control of our own
        # character as a real client does; the server ignores movement until then.
        await self.wait_until(lambda: self.guid in self.objects.objects, timeout=10)
        await self.perception.refresh()
        self._tasks.append(asyncio.create_task(self.perception.run(), name="perception"))
        self.conn.send(packets.CMSG_SET_ACTIVE_MOVER, packets.guid_body(self.guid))
        await self.conn.drain()
        if self._cinematic is not None:  # a new character: the intro plays first
            await self._cinematic

    async def logout(self) -> bool:
        """Log out cleanly and return whether the server confirmed it."""
        if self.conn is None:
            return False
        await self._let_movement_land()
        confirmed = False
        reply = asyncio.ensure_future(
            self._wait_for(lambda packet: packet.name == "SMSG_LOGOUT_COMPLETE", timeout=30)
        )
        try:
            self.conn.send(packets.CMSG_LOGOUT_REQUEST)
            await self.conn.drain()
            await reply
            confirmed = True
        except (OSError, ClientError, TimeoutError):
            pass
        finally:
            if not reply.done():
                reply.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reply
            self.journal.record("logged_out", confirmed=confirmed)
            await self.close()
        return confirmed

    async def _let_movement_land(self) -> None:
        # The server handles movement in its own queue, apart from logout and
        # disconnects, so leaving right after moving can save the character before its
        # last movement is applied. Nothing answers movement, so give it a moment.
        settle = self._last_movement_at + MOVEMENT_SETTLE_S - time.monotonic()
        if settle > 0 and self.conn is not None:
            await asyncio.sleep(settle)

    async def close(self) -> None:
        """Disconnect at once; the server saves the character when it drops it."""
        await self._let_movement_land()
        await self._stop_runtime()
        self.journal.close()
        self.closed.set()

    async def _stop_runtime(self) -> None:
        tasks = list(self._tasks)
        if self._cinematic is not None and not self._cinematic.done():
            tasks.append(self._cinematic)
        self._tasks = []
        self._cinematic = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self.conn is not None:
            with contextlib.suppress(Exception):
                await self.conn.close()
            self.conn = None
        self.session = None
        for _, future in self._waiters:
            if not future.done():
                future.cancel()
        self._waiters.clear()
        self._pending_queries.clear()

    def _reset_client_observations(self) -> None:
        self.objects.clear()
        self.reputation.standings.clear()
        self.reputation.forced.clear()
        self.position = None
        self.map_id = None
        self._forced_movement_flags = 0
        self._movement_flags = 0
        self._last_movement_at = -math.inf
        self._move_interrupted = False
        self._speed_changed.clear()
        self._carried_self_fields = None
        self._vendor_inventory = None
        self._reset_travel_runtime_context()
        self._reset_gameplay_observations()
        self._reset_aura_observations()
        self._reset_cooldowns()
        self._reset_trade()
        self._reset_quest_observations()
        self._reset_readable_observations()
        self._reset_profession_observations()
        self._reset_portal_observations()
        self._reset_transport_observations()
        self._reset_mail_observations()
        self._reset_party_observations()
        self._reset_trainer_observations()
        self._reset_binding_observations()
        self._reset_auction_observations()
        self._reset_flight_observations()

    async def reconnect(self) -> None:
        """Reconnect this same account and character after a game-server outage.

        Current world observations and PC windows are discarded before login so
        stale pre-disconnect state never crosses the boundary. The journal remains
        append-only, and the caller owns any higher-level persistent memory.
        """
        name = self.character.name if self.character is not None else None
        if not name:
            raise ClientError("cannot reconnect before a character has been selected")
        await self._stop_runtime()
        self._reset_client_observations()
        self.journal.reopen()
        self.closed.clear()
        try:
            await self.connect()
            await self.enter_world(name)
        except asyncio.CancelledError:
            await self._stop_runtime()
            self.closed.set()
            raise
        except Exception as exc:
            await self._stop_runtime()
            self.closed.set()
            raise ClientError(f"could not reconnect {name}: {type(exc).__name__}: {exc}") from exc
        self.journal.record("reconnected", character=name)

    # ------------------------------------------------------------------ waiting

    def _wait_for(self, predicate: Callable[[Packet], bool], timeout: float) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        self._waiters.append((predicate, future))
        return asyncio.wait_for(future, timeout)

    async def wait_until(self, condition: Callable[[], bool], timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline or self.closed.is_set():
                return False
            await asyncio.sleep(0.05)
        return True

    # ------------------------------------------------------------ read and dispatch

    async def _read_loop(self) -> None:
        assert self.conn is not None
        try:
            while True:
                packet = await self.conn.recv()
                self._dispatch(packet)
                for entry in list(self._waiters):
                    predicate, future = entry
                    if future.done():
                        self._waiters.remove(entry)
                    elif packet.error is None and predicate(packet):
                        future.set_result(packet)
                        self._waiters.remove(entry)
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            self.journal.record("disconnected", reason=type(exc).__name__)
            self.closed.set()

    async def _ping_loop(self) -> None:
        assert self.conn is not None
        try:
            while True:
                await asyncio.sleep(PING_INTERVAL_S)
                self._ping_seq += 1
                self.conn.send(packets.CMSG_PING, packets.ping(self._ping_seq, 0))
                await self.conn.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            self.closed.set()

    def _dispatch(self, packet: Packet) -> None:
        with self.journal.packet(packet.name):
            self._dispatch_observation(packet)

    def _dispatch_observation(self, packet: Packet) -> None:
        if packet.error is not None:
            if packet.error != "unknown opcode":
                self.journal.record("unparsed", opcode=packet.name, error=packet.error)
            return
        handler = getattr(self, f"_on_{packet.name}", None)
        if handler is None and packet.name.startswith("MSG_MOVE_"):
            handler = self._on_other_moved
        if handler is None:
            if packet.name.startswith("SMSG_ATTACKSWING_"):
                self._failure("attack", packet.name.removeprefix("SMSG_ATTACKSWING_").lower())
            return
        try:
            handler(packet.message)
        except Exception as exc:  # one bad message must not stop the client
            self.journal.record(
                "client_error", opcode=packet.name, error=f"{type(exc).__name__}: {exc}"
            )

    def _on_SMSG_UPDATE_OBJECT(self, m) -> None:
        for update in m.objects:
            t = update.update_type
            if t in (wm.UpdateType.CREATE_OBJECT, wm.UpdateType.CREATE_OBJECT2):
                obj = self.objects.create(
                    update.guid3, update.object_type, update.movement2, update.mask2
                )
                if obj.guid == self.guid:
                    # Self skips _learn_spawn. Login already identified this GUID,
                    # even when no subsequent name query is sent after reconnect.
                    obj.name = self._player_names.get(obj.guid)
                if obj.guid == self.guid and self._carried_self_fields is not None:
                    obj.fields = {**self._carried_self_fields, **obj.fields}
                    self._carried_self_fields = None
                if (
                    self._transport is not None
                    and obj.guid == self._transport["guid"]
                    and obj.transport_progress_ms is not None
                ):
                    self._transport["phase_ms"] = (
                        obj.transport_progress_ms % self._transport["schedule"].period_ms
                    )
                    self._transport["phase_at"] = obj.transport_progress_at or time.monotonic()
                if obj.guid == self.guid:
                    self._observe_auras(obj, created=True)
                    self._refresh_quest_log()
                    self._refresh_professions()
                    block = update.movement2
                    if block is not None and block.running_speed:
                        self.run_speed = block.running_speed
                    if obj.position is not None:
                        self.position = obj.position
                        self._sync_area_triggers(reset=True)
                    self._observe_corpse_state()
                    continue
                if obj.kind in ("item", "container"):
                    self._identify_item(obj)
                elif obj.kind in WORLD_KINDS:
                    self._learn_spawn(obj)
                    if self.objects.get(obj.guid) is obj:
                        self._appeared(obj)
            elif t == wm.UpdateType.VALUES:
                was_visible = self.objects.get(update.guid1) is not None
                obj, changed = self.objects.update_values(update.guid1, update.mask1)
                if obj is not None and obj.kind in WORLD_KINDS and obj.guid != self.guid:
                    if wm.UpdateMaskValue.UNIT_NPC_FLAGS in changed and obj.is_unit:
                        self._observe_questgiver(obj)
                    if self.objects.get(obj.guid) is None:
                        if was_visible:
                            self._disappeared(obj)
                        if obj.kind == "gameobject" and not obj.inactive_for_player:
                            self._identify(obj)
                        continue
                    if not was_visible:
                        self._appeared(obj)
                        continue
                if update.guid1 == self.guid:
                    self._refresh_quest_log()
                    self._refresh_professions()
                    self._observe_corpse_state()
                if obj is not None and obj.is_unit:
                    if wm.UpdateMaskValue.UNIT_FLAGS in changed or any(
                        field in AURA_FIELDS for field in changed
                    ):
                        self._observe_auras(obj)
                    stats = self.perception.unit_fields(obj, obj.unit_stats())
                    keys = {
                        wm.UpdateMaskValue.UNIT_HEALTH,
                        wm.UpdateMaskValue.UNIT_LEVEL,
                        wm.UpdateMaskValue.UNIT_MAXHEALTH,
                        wm.UpdateMaskValue.UNIT_POWER1,
                        wm.UpdateMaskValue.UNIT_POWER2,
                        wm.UpdateMaskValue.UNIT_POWER4,
                        wm.UpdateMaskValue.UNIT_MAXPOWER1,
                        wm.UpdateMaskValue.UNIT_MAXPOWER2,
                        wm.UpdateMaskValue.UNIT_MAXPOWER4,
                        wm.UpdateMaskValue.UNIT_BYTES_0,
                        wm.UpdateMaskValue.UNIT_FLAGS,
                        wm.UpdateMaskValue.UNIT_DYNAMIC_FLAGS,
                        wm.UpdateMaskValue.UNIT_NPC_FLAGS,
                    }
                    if changed.keys() & keys:
                        self.journal.record("unit_changed", guid=guid_text(obj.guid), **stats)
                    if changed.keys() & {
                        wm.UpdateMaskValue.UNIT_TARGET,
                        wm.UpdateMaskValue.UNIT_TARGET + 1,
                    }:
                        target = self.perception.unit_fields(obj, obj.describe())["target"]
                        self.journal.record(
                            "unit_target_changed", guid=guid_text(obj.guid), target=target
                        )
                if obj is not None and obj.kind in ("item", "container"):
                    self._observe_item_update(obj, changed)
            elif t == wm.UpdateType.MOVEMENT:
                pos = position_from_block(update.movement1)
                if pos is not None:
                    self._observe_world_movement(
                        update.guid2,
                        pos,
                        transport_progress_ms=getattr(
                            update.movement1, "transport_progress_in_ms", None
                        ),
                    )
            elif t == wm.UpdateType.OUT_OF_RANGE_OBJECTS:
                for guid in update.guids or []:
                    self._forget(guid)

    _on_SMSG_COMPRESSED_UPDATE_OBJECT = _on_SMSG_UPDATE_OBJECT

    def _on_SMSG_DESTROY_OBJECT(self, m) -> None:
        self._forget(m.guid)

    def _learn_spawn(self, obj: WorldObject) -> None:
        """Fetch client metadata at stream entry, independently of visibility."""
        if obj.kind in ("creature", "gameobject") and self.perception.eligible(obj):
            self._identify(obj)
            self._observe_questgiver(obj)

    def _appeared(self, obj: WorldObject) -> None:
        self._identify(obj)
        if obj.is_unit:
            self._observe_auras(obj, created=True)
        if obj.kind == "gameobject" and (info := self._gameobject_info.get(obj.entry)):
            self._publish_gameobject_template(obj.entry, info, obj.name)
        self.journal.record("appeared", map_id=self.map_id, **self._describe_nearby(obj))

    def _forget(self, guid: int) -> None:
        obj = self.objects.remove(guid)
        if obj is not None and guid != self.guid and obj.kind in WORLD_KINDS:
            self._disappeared(obj)

    def _disappeared(self, obj: WorldObject) -> None:
        guid = obj.guid
        self._forget_trade_peer(guid)
        self._forget_party_observation(guid)
        self._auras.pop(guid, None)
        self.journal.record(
            "disappeared", guid=guid_text(guid), type=obj.kind, name=obj.name, entry=obj.entry
        )

    def _on_other_moved(self, m) -> None:
        if m.guid == self.guid:
            return
        p = m.info.position
        self._observe_world_movement(m.guid, Position(p.x, p.y, p.z, m.info.orientation))

    def _observe_world_movement(
        self, guid: int, position: Position, *, transport_progress_ms: int | None = None
    ) -> None:
        previous_object = self.objects.get(guid)
        previous = previous_object.current_position() if previous_object is not None else None
        obj = self.objects.move(guid, position, transport_progress_ms=transport_progress_ms)
        if (
            obj is not None
            and obj.kind == "player"
            and self.objects.get(guid) is obj
            and guid != self.guid
            and (previous is None or previous.distance_to(position) >= 0.1)
        ):
            self.journal.record("entity_moved", **self._describe_nearby(obj))

    def _send_forced_movement_ack(self, opcode: int, counter: int, value=None) -> None:
        if self.conn is None or self.guid is None or self.position is None:
            return
        assert self.conn is not None
        self._last_movement_at = time.monotonic()
        self.conn.send(
            opcode,
            packets.forced_movement_ack(self.guid, counter, self._movement_info(), value),
        )

    def _on_forced_speed_change(self, m, opcode: int, *, run: bool = False) -> None:
        if m.guid != self.guid:
            return
        if run:
            self.run_speed = m.speed
            self._speed_changed.set()
        self._send_forced_movement_ack(opcode, m.move_event, float(m.speed))
        self.journal.record("movement_speed_forced", counter=m.move_event, speed=round(m.speed, 3))

    def _on_SMSG_FORCE_RUN_SPEED_CHANGE(self, m) -> None:
        self._on_forced_speed_change(m, packets.CMSG_FORCE_RUN_SPEED_CHANGE_ACK, run=True)

    def _on_SMSG_FORCE_RUN_BACK_SPEED_CHANGE(self, m) -> None:
        self._on_forced_speed_change(m, packets.CMSG_FORCE_RUN_BACK_SPEED_CHANGE_ACK)

    def _on_SMSG_FORCE_SWIM_SPEED_CHANGE(self, m) -> None:
        self._on_forced_speed_change(m, packets.CMSG_FORCE_SWIM_SPEED_CHANGE_ACK)

    def _on_SMSG_FORCE_WALK_SPEED_CHANGE(self, m) -> None:
        self._on_forced_speed_change(m, packets.CMSG_FORCE_WALK_SPEED_CHANGE_ACK)

    def _on_SMSG_FORCE_SWIM_BACK_SPEED_CHANGE(self, m) -> None:
        self._on_forced_speed_change(m, packets.CMSG_FORCE_SWIM_BACK_SPEED_CHANGE_ACK)

    def _on_SMSG_FORCE_TURN_RATE_CHANGE(self, m) -> None:
        self._on_forced_speed_change(m, packets.CMSG_FORCE_TURN_RATE_CHANGE_ACK)

    def _on_forced_movement_flag(
        self,
        m,
        opcode: int,
        flag: int,
        apply: bool,
        *,
        ack_apply: bool = True,
    ) -> None:
        if m.guid != self.guid:
            return
        if apply:
            self._forced_movement_flags |= flag
        else:
            self._forced_movement_flags &= ~flag
        if apply and flag == packets.MOVEFLAG_ROOT:
            self._move_interrupted = True
            self._movement_flags &= ~packets.MOVEFLAG_MASK_MOVING
            self._speed_changed.set()
        self._send_forced_movement_ack(opcode, m.counter, int(apply) if ack_apply else None)
        self.journal.record("movement_flag_forced", flag=flag, apply=apply, counter=m.counter)

    def _on_SMSG_FORCE_MOVE_ROOT(self, m) -> None:
        self._on_forced_movement_flag(
            m,
            packets.CMSG_FORCE_MOVE_ROOT_ACK,
            packets.MOVEFLAG_ROOT,
            True,
            ack_apply=False,
        )

    def _on_SMSG_FORCE_MOVE_UNROOT(self, m) -> None:
        self._on_forced_movement_flag(
            m,
            packets.CMSG_FORCE_MOVE_UNROOT_ACK,
            packets.MOVEFLAG_ROOT,
            False,
            ack_apply=False,
        )

    def _on_SMSG_MOVE_WATER_WALK(self, m) -> None:
        self._on_forced_movement_flag(
            m, packets.CMSG_MOVE_WATER_WALK_ACK, packets.MOVEFLAG_WATERWALKING, True
        )

    def _on_SMSG_MOVE_LAND_WALK(self, m) -> None:
        self._on_forced_movement_flag(
            m, packets.CMSG_MOVE_WATER_WALK_ACK, packets.MOVEFLAG_WATERWALKING, False
        )

    def _on_SMSG_MOVE_FEATHER_FALL(self, m) -> None:
        self._on_forced_movement_flag(
            m, packets.CMSG_MOVE_FEATHER_FALL_ACK, packets.MOVEFLAG_SAFE_FALL, True
        )

    def _on_SMSG_MOVE_NORMAL_FALL(self, m) -> None:
        self._on_forced_movement_flag(
            m, packets.CMSG_MOVE_FEATHER_FALL_ACK, packets.MOVEFLAG_SAFE_FALL, False
        )

    def _on_SMSG_MOVE_SET_HOVER(self, m) -> None:
        self._on_forced_movement_flag(m, packets.CMSG_MOVE_HOVER_ACK, packets.MOVEFLAG_HOVER, True)

    def _on_SMSG_MOVE_UNSET_HOVER(self, m) -> None:
        self._on_forced_movement_flag(m, packets.CMSG_MOVE_HOVER_ACK, packets.MOVEFLAG_HOVER, False)

    def _on_SMSG_COMPRESSED_MOVES(self, m) -> None:
        # The server batches ordinary movement messages when many units move nearby.
        for packet in m.packets:
            self._dispatch(packet)

    def _on_SMSG_MONSTER_MOVE(self, m) -> None:
        obj = self.objects.raw(m.guid)
        if obj is None:
            return
        start = Position(m.spline_point.x, m.spline_point.y, m.spline_point.z)
        points = m.splines.splines if m.splines else []
        if not points or not m.duration:
            obj.position, obj.spline = start, None
            return
        end_v = points[0]
        end = Position(end_v.x, end_v.y, end_v.z, math.atan2(end_v.y - start.y, end_v.x - start.x))
        obj.position = end
        obj.spline = Spline(start, end, time.time(), m.duration / 1000)

    def _on_MSG_MOVE_TELEPORT_ACK_Server(self, m) -> None:
        if m.guid != self.guid:
            return
        from_map = self.map_id
        from_position = self.position.rounded() if self.position is not None else None
        p = m.info.position
        self.position = Position(p.x, p.y, p.z, m.info.orientation)
        self._sync_area_triggers(reset=True)
        self._move_interrupted = True
        assert self.conn is not None
        self.conn.send(
            packets.MSG_MOVE_TELEPORT_ACK,
            packets.teleport_ack(self.guid, m.movement_counter, self._ms()),
        )
        self.journal.record("teleported", map=self.map_id, position=self.position.rounded())
        self._travel_on_teleport(from_map, from_position, self.map_id, self.position.rounded())
        self._travel_track_position()
        self._finish_auto_area_trigger()

    def _on_SMSG_NEW_WORLD(self, m) -> None:
        from_map = self.map_id
        from_position = self.position.rounded() if self.position is not None else None
        raw_position = Position(m.position.x, m.position.y, m.position.z, m.orientation)
        self.map_id = m.map.value
        self.position = raw_position
        self._move_interrupted = True
        if self.me is not None:
            self._carried_self_fields = dict(self.me.fields)
        self.objects.clear()
        self._visible_portals.clear()
        own_auras = self._auras.get(self.guid, {})
        self._auras.clear()
        if self.guid is not None:
            self._auras[self.guid] = own_auras
        self._clear_visible_party_observations()
        self._reset_trade()
        self._reset_environment_observations()
        assert self.conn is not None
        self.conn.send(packets.MSG_MOVE_WORLDPORT_ACK)
        teleported = {"map": self.map_id, "position": self.position.rounded()}
        if self._transport is not None:
            ride = self._transport
            previous_map = ride.get("map_id")
            ride["map_id"] = self.map_id
            # A transport passenger's SMSG_NEW_WORLD carries the local deck
            # offset, not a world position. Reconstruct the world position
            # from the schedule and the boarded local offset.
            self._sync_transport_position()
            teleported["position"] = self.position.rounded()
            teleported["transport"] = guid_text(ride["guid"])
            teleported["transport_local_position"] = raw_position.rounded()
            pending = self._pending_transport_transfer
            self._pending_transport_transfer = None
            if previous_map != self.map_id:
                self.journal.record(
                    "transport_map_changed",
                    transport=guid_text(self._transport["guid"]),
                    entry=self._transport["entry"],
                    from_map=previous_map,
                    to_map=self.map_id,
                    position=self.position.rounded(),
                    pending_transport=pending.get("transport") if pending else None,
                )
        self._sync_area_triggers(reset=True)
        self.journal.record("teleported", **teleported)
        self._travel_on_teleport(from_map, from_position, self.map_id, self.position.rounded())
        self._travel_track_position()
        self._finish_auto_area_trigger()

    def _on_SMSG_TRIGGER_CINEMATIC(self, m) -> None:
        # A new character's first login plays the intro cinematic, and the server moves
        # the player's view along its camera path until the client reports the end.
        # Until then the character cannot see, or be seen updating by, players around
        # it. A player can skip it with Escape after a moment, which sends the same
        # message; until then they cannot move, so enter_world waits for the skip.
        cinematic = int(getattr(m.cinematic_sequence_id, "value", m.cinematic_sequence_id))
        self._cinematic = asyncio.create_task(self._skip_cinematic(cinematic), name="cinematic")

    async def _skip_cinematic(self, cinematic: int) -> None:
        await asyncio.sleep(CINEMATIC_SKIP_DELAY_S)
        assert self.conn is not None
        self.conn.send(packets.CMSG_COMPLETE_CINEMATIC)
        await self.conn.drain()
        # The server handles this in the same queue as name queries, so after sync()
        # it has moved the view back and sent what is around the character again.
        await self.sync()
        self.journal.record("cinematic_skipped", cinematic=cinematic)

    def _on_SMSG_CHAT_PLAYER_NOT_FOUND(self, m) -> None:
        self.journal.record("whisper_unavailable", recipient=m.name, chat_type="whisper")

    def _on_SMSG_MESSAGECHAT(self, m) -> None:
        sender = m.speech_bubble_credit or m.sender1 or m.sender2 or m.player
        name = m.sender_name or m.monster_name
        if name is None and sender:
            name = self._player_names.get(sender)
            obj = self.objects.get(sender)
            if name is None and obj is not None:
                name = obj.name
            if name is None:
                self._query_name(sender)
        event = {
            "chat_type": m.chat_type.name.lower(),
            "language": m.language.name.lower(),
            "message": m.message,
        }
        if m.channel_name:
            event["channel"] = m.channel_name
        if sender:
            event["sender_guid"] = f"0x{sender:016X}"
        if name:
            event["sender"] = name
        if sender != self.guid:
            self.journal.record("chat", **event)

    # ------------------------------------------------------------------ names

    def _identify(self, obj: WorldObject) -> None:
        if obj.kind == "creature":
            obj.name = self._creature_names.get(obj.entry)
            if obj.name is None:
                self._query(
                    "creature",
                    obj.entry,
                    packets.CMSG_CREATURE_QUERY,
                    packets.creature_query(obj.entry, obj.guid),
                )
        elif obj.kind == "gameobject":
            obj.name = self._gameobject_names.get(obj.entry)
            if obj.name is None:
                self._query(
                    "gameobject",
                    obj.entry,
                    packets.CMSG_GAMEOBJECT_QUERY,
                    packets.gameobject_query(obj.entry, obj.guid),
                )
        elif obj.kind == "player":
            obj.name = self._player_names.get(obj.guid)
            if obj.name is None:
                self._query_name(obj.guid)

    def _query_name(self, guid: int) -> None:
        self._query("player", guid, packets.CMSG_NAME_QUERY, packets.guid_body(guid))

    def _query(self, kind: str, key: int, opcode: int, body: bytes) -> None:
        if (kind, key) in self._pending_queries or self.conn is None:
            return
        self._pending_queries.add((kind, key))
        self.conn.send(opcode, body)

    def _named(self, kind: str, match: Callable[[WorldObject], bool], name: str) -> None:
        for obj in self.objects.objects.values():
            if obj.kind == kind and match(obj) and obj.name != name:
                obj.name = name
                self.journal.record("identified", map_id=self.map_id, **self._describe_nearby(obj))

    def _on_SMSG_CREATURE_QUERY_RESPONSE(self, m) -> None:
        entry = m.creature_entry & 0x7FFFFFFF  # the high bit marks "unknown entry"
        self._pending_queries.discard(("creature", entry))
        if m.name1:
            self._creature_names[entry] = m.name1
            self._named("creature", lambda o: o.entry == entry, m.name1)

    def _on_SMSG_EXPLORATION_EXPERIENCE(self, m) -> None:
        self.journal.record("area_discovered", area=int(m.area.value), experience=m.experience)
        self._travel_on_area_discovered(int(m.area.value))

    def _on_SMSG_GAMEOBJECT_QUERY_RESPONSE(self, m) -> None:
        entry = m.entry_id & 0x7FFFFFFF
        self._pending_queries.discard(("gameobject", entry))
        if m.name1:
            self._gameobject_names[entry] = m.name1
            self._named("gameobject", lambda o: o.entry == entry, m.name1)
        self._observe_gameobject_template(entry, m)

    def _on_SMSG_NAME_QUERY_RESPONSE(self, m) -> None:
        self._pending_queries.discard(("player", m.guid))
        self._player_names[m.guid] = m.character_name
        for letter in self.mails.values():
            if letter.get("sender") == m.guid and letter.get("sender_name") != m.character_name:
                letter["sender_name"] = m.character_name
                self.journal.record(
                    "mail_sender_identified",
                    mail_id=letter["id"],
                    sender=m.character_name,
                    guid=m.guid,
                )
        self._named("player", lambda o: o.guid == m.guid, m.character_name)

    # ------------------------------------------------------------------ actions

    @property
    def me(self) -> WorldObject | None:
        return self.objects.get(self.guid) if self.guid is not None else None

    @property
    def explored_area_flags(self) -> list[int] | None:
        """Area flags in this character's server-provided exploration bitset."""
        me = self.me
        if me is None:
            return None
        start = wm.UpdateMaskValue.PLAYER_EXPLORED_ZONES_1
        end = wm.UpdateMaskValue.PLAYER_REST_STATE_EXPERIENCE
        return [
            word * 32 + bit
            for word, field in enumerate(range(start, end))
            if (mask := me.fields.get(field, 0))
            for bit in range(32)
            if mask & (1 << bit)
        ]

    def nearby(self, radius: float = 50.0) -> list[dict]:
        if self.position is None:
            return []
        observations = []
        for obj in self.objects.nearby(self.position, radius, exclude=self.guid):
            observations.append(self._describe_nearby(obj))
        return observations

    def nearby_roads(self, radius: float = DEFAULT_ROAD_VIEW_RADIUS) -> dict:
        """Return local prebaked road segments and junctions around this character."""
        if self.map_id is None or self.position is None:
            return {
                "available": False,
                "reason": "not_in_world",
                "segments": [],
                "junctions": [],
                "endpoints": [],
            }
        if (
            isinstance(radius, bool)
            or not isinstance(radius, (int, float))
            or not math.isfinite(radius)
            or radius <= 0
        ):
            return {
                "available": False,
                "reason": "invalid_radius",
                "segments": [],
                "junctions": [],
                "endpoints": [],
            }
        observation = self.road_book.nearby(
            self.map_id, self.position.x, self.position.y, float(radius)
        )
        self._travel_on_road_visibility(observation)
        return observation

    def recent_attacker_guids(self, *, window_seconds: float = 600.0) -> set[int]:
        """Return units observed attacking this character in the recent journal."""
        if self.guid is None:
            return set()
        own = _guid_int(self.guid)
        since = time.time() - max(1.0, window_seconds)
        attackers: set[int] = set()
        for event in self.journal.query(
            (
                "attack_started",
                "melee",
                "spell_damage",
            ),
            since=since,
        ):
            attacker = _guid_int(event.get("attacker"))
            if attacker is None or attacker == own:
                continue
            target = _guid_int(event.get("target"))
            if target != own:
                continue
            attackers.add(attacker)
        return attackers

    def observe(self, guid: int) -> dict | None:
        obj = self.objects.get(guid)
        if obj is None or obj.kind not in WORLD_KINDS:
            return None
        return self._describe_nearby(obj)

    def _on_SMSG_INITIALIZE_FACTIONS(self, rows):
        self.reputation.initialize(rows)
        self.journal.record("reputation_changed", update="initialized")

    def _on_SMSG_SET_FACTION_STANDING(self, rows):
        self.reputation.update(rows)
        self.journal.record("reputation_changed", update="standing")

    def _on_SMSG_SET_FACTION_VISIBLE(self, slot):
        self.reputation.reveal(slot)
        self.journal.record("reputation_changed", update="visible")

    def _on_SMSG_SET_FORCED_REACTIONS(self, rows):
        self.reputation.forced = dict(rows)
        self.journal.record("reputation_changed", update="forced")

    def _disposition(self, obj):
        if self.me is None:
            return None, {}
        return self.reputation.disposition(
            obj.fields.get(wm.UpdateMaskValue.UNIT_FACTIONTEMPLATE, 0),
            self.me.fields.get(wm.UpdateMaskValue.UNIT_FACTIONTEMPLATE, 0),
            bool(self.me.fields.get(wm.UpdateMaskValue.PLAYER_FLAGS, 0) & 0x100),
        )

    def _reaction(self, obj: WorldObject):
        return self._disposition(obj)[0]

    def _describe_nearby(self, obj: WorldObject) -> dict:
        observation = obj.describe(self.position)
        if obj.is_unit:
            self.perception.unit_fields(obj, observation)
            observation["auras"] = self.auras(obj.guid)
        if obj.kind == "gameobject" or obj.is_unit:
            blocker = interaction_blocker(obj)
            observation["interactable"] = blocker is None
            observation["selectable"] = (
                blocker != "not_selectable" if obj.is_unit else blocker is None
            )
            if blocker:
                observation["interaction_blocked"] = blocker
        if obj.kind == "creature" and self.me is not None:
            reaction, restrictions = self._disposition(obj)
            observation.update(restrictions)
            if reaction is not None:
                observation["static_faction_reaction"] = reaction
            observation["attackable"] = observation["alive"] and not combat_target_blocker(
                observation
            )
            if self.position is not None and (position := observation.get("position")) is not None:
                observation["bearing"] = compass_bearing(
                    position["x"] - self.position.x,
                    position["y"] - self.position.y,
                )
        if obj.kind == "gameobject" and obj.gameobject_type == 3:
            requirements = self._gathering_requirements(self._gameobject_info.get(obj.entry))
            observation["lootable"] = not requirements and observation["interactable"]
            if requirements:
                observation["gathering_requirements"] = requirements
        if obj.questgiver_status is not None:
            status = obj.questgiver_status
            observation["quest_status"] = status
            observation["quest_marker"] = questgiver_marker(status)
        return observation

    async def sync(self, timeout: float = 10.0) -> None:
        """Wait until the server has handled this client's earlier chat, queries and
        other world messages: it handles those in order, so the answer to a name query
        sent now comes after them.

        Not movement: the server handles movement in a separate queue, and nothing
        in that queue is answered, so no barrier for it exists. To know the server
        applied a move, check its effect (another client seeing it, or the saved
        position after `saveall`).
        """
        assert self.conn is not None and self.guid is not None
        self._pending_queries.discard(("player", self.guid))
        await self._request(
            packets.CMSG_NAME_QUERY,
            packets.guid_body(self.guid),
            lambda p: p.name == "SMSG_NAME_QUERY_RESPONSE" and p.message.guid == self.guid,
            timeout,
        )

    async def say(self, message: str) -> None:
        assert self.conn is not None
        self.conn.send(
            packets.CMSG_MESSAGECHAT, packets.say(message, packets.default_language(self.race))
        )
        await self.conn.drain()
        self.journal.record("said", message=message)

    async def whisper(self, recipient: str, message: str) -> None:
        assert self.conn is not None
        body = packets.whisper(recipient, message, packets.default_language(self.race))
        self.conn.send(packets.CMSG_MESSAGECHAT, body)
        await self.conn.drain()
        self.journal.record("said", chat_type="whisper", recipient=recipient, message=message)

    async def join_channel(self, channel: str, password: str = "", timeout: float = 5.0) -> None:
        """Join a custom chat channel and wait for the server's join result."""
        assert self.conn is not None
        accepted = {
            wm.ChatNotify.YOU_JOINED_NOTICE,
            wm.ChatNotify.PLAYER_ALREADY_MEMBER_NOTICE,
        }
        failed = {
            wm.ChatNotify.WRONG_PASSWORD_NOTICE,
            wm.ChatNotify.WRONG_FACTION_NOTICE,
            wm.ChatNotify.BANNED_NOTICE,
            wm.ChatNotify.INVALID_NAME_NOTICE,
        }
        packet = await self._request(
            packets.CMSG_JOIN_CHANNEL,
            packets.join_channel(channel, password),
            lambda p: (
                p.name == "SMSG_CHANNEL_NOTIFY"
                and p.message.channel_name.lower() == channel.lower()
                and p.message.notify_type in accepted | failed
            ),
            timeout,
        )
        if packet.message.notify_type in failed:
            raise ClientError(
                f"could not join channel {channel!r}: {packet.message.notify_type.name}"
            )
        self.journal.record("channel_joined", channel=channel)

    async def send_channel_message(
        self,
        channel: str,
        message: str,
        language: int | None = None,
    ) -> None:
        """Send one message to an already-joined custom chat channel."""
        assert self.conn is not None
        if language is None:
            language = packets.default_language(self.race)
        self.conn.send(
            packets.CMSG_MESSAGECHAT,
            packets.channel_message(channel, message, language),
        )
        await self.conn.drain()

    def _movement_info(self) -> packets.MovementInfo:
        """The movement block the client would send in its current state."""
        assert self.position is not None
        flags = self._movement_flags | self._forced_movement_flags
        transport_guid = None
        transport_x = transport_y = transport_z = transport_orientation = 0.0
        if self._transport is not None:
            self._sync_transport_position()
            flags |= packets.MOVEFLAG_ONTRANSPORT
            transport_guid = self._transport["guid"]
            transport_x, transport_y, transport_z, transport_orientation = self._transport["local"]
        if flags & packets.MOVEFLAG_ROOT:
            flags &= ~packets.MOVEFLAG_MASK_MOVING
        p = self.position
        return packets.MovementInfo(
            p.x,
            p.y,
            p.z,
            p.orientation,
            self._ms(),
            flags,
            transport_guid=transport_guid,
            transport_x=transport_x,
            transport_y=transport_y,
            transport_z=transport_z,
            transport_orientation=transport_orientation,
        )

    def _movement(self, flags: int) -> bytes:
        """The body of a movement message about to be sent."""
        self._travel_track_position()
        self._movement_flags = flags
        self._last_movement_at = time.monotonic()
        return self._movement_info().pack()

    async def move_to(
        self,
        x: float,
        y: float,
        z: float,
        pathfind: bool = True,
        max_yards: float | None = None,
    ) -> dict:
        """Run to (x, y, z) the way a real client does: start, a heartbeat every 0.5 s,
        a facing update at each turn, stop. ``max_yards`` bounds a pathfind route to
        one safe travel segment and reports the remaining planned path.

        With `pathfind` the route comes from the navigation service and follows the
        ground; without it the client runs in a straight line (only safe on flat,
        open ground). Returns a dict whose `result` is "arrived", "partial" (stopped
        at the closest reachable point), "no_path", "failed" or "interrupted".
        """
        async with self._moving:
            goal = Position(x, y, z)
            if self.dead and not self.ghost:
                return self._move_failed(goal, "failed", "dead")
            if self._transport is not None:
                return self._move_failed(goal, "failed", "on_transport")
            assert self.conn is not None and self.position is not None and self.map_id is not None
            if self._forced_movement_flags & packets.MOVEFLAG_ROOT and not await self.wait_until(
                lambda: not (self._forced_movement_flags & packets.MOVEFLAG_ROOT),
                timeout=5.0,
            ):
                return self._move_failed(goal, "failed", "rooted")
            start = (self.position.x, self.position.y, self.position.z)
            if max_yards is not None and (
                isinstance(max_yards, bool)
                or not isinstance(max_yards, (int, float))
                or not math.isfinite(max_yards)
                or max_yards <= 0
            ):
                return self._move_failed(goal, "failed", "invalid_max_yards")
            if self.position.distance_to(goal) <= 1.0:
                return {"result": "arrived", "position": self.position.rounded()}
            status = "complete"
            step_limited = False
            planned_total = 0.0
            if pathfind:
                if self.navigator is None:
                    return self._move_failed(goal, "failed", "no navigation service configured")
                try:
                    path = await self.navigator.apath(self.map_id, start, (x, y, z))
                except NavigationError as exc:
                    return self._move_failed(goal, "failed", str(exc))
                if not path.found:
                    return self._move_failed(goal, "no_path", path.reason or "no route")
                points = [start, *path.points[1:]]
                status = path.status
                if max_yards is not None:
                    limited, planned_total = _limit_polyline(points, float(max_yards))
                    if planned_total > float(max_yards) + 0.5:
                        points = limited
                        step_limited = True
                        status = "partial"
            else:
                points = [start, (x, y, z)]
            result = await self._follow(points, Position(*points[-1]))
            if step_limited:
                result["requested_goal"] = goal.rounded()
                result["planned_path_yards"] = round(planned_total, 1)
                if result["result"] == "arrived":
                    result["result"] = "partial"
                    result["stopped"] = "step_limit"
                    result["max_yards"] = round(float(max_yards), 1)
                    result["remaining_yards"] = round(max(0.0, planned_total - float(max_yards)), 1)
            if result["result"] == "arrived" and status == "partial":
                result["result"] = "partial"
            return result

    async def _road_height_hint(self, x: float, y: float, reference_z: float) -> float | None:
        assert self.navigator is not None and self.map_id is not None
        try:
            return await self.navigator.aheight(self.map_id, (x, y, reference_z), search=200.0)
        except NavigationError:
            return None

    async def _plan_road_movement(
        self,
        road_points: list[list[float]] | list[tuple[float, float]],
        *,
        offroad_goal: tuple[float, float, float | None] | None = None,
        strict_road: bool = False,
    ) -> tuple[list[tuple[float, float, float]] | None, dict]:
        assert self.navigator is not None and self.map_id is not None and self.position is not None
        start = (self.position.x, self.position.y, self.position.z)
        spacing = FOLLOW_ROAD_CHECKPOINT_YARDS if strict_road else ROAD_WAYPOINT_YARDS
        waypoints = _road_waypoints(road_points, spacing)
        if not waypoints:
            return None, {"reason": "no_road"}
        targets: list[tuple[float, float, float | None, str]] = [
            (x, y, None, "road") for x, y in waypoints
        ]
        if offroad_goal is not None:
            gx, gy, gz = offroad_goal
            offset = math.dist((gx, gy), waypoints[-1]) > 0.25
            height_differs = gz is not None and abs(gz - start[2]) > 0.25
            if offset or height_differs:
                targets.append((gx, gy, gz, "goal"))

        last_road_index = max(
            (index for index, target in enumerate(targets) if target[3] == "road"),
            default=-1,
        )
        current = start
        combined = [start]
        partial = False
        legs = 0
        skipped = 0
        index = 0
        while index < len(targets):
            tx, ty, tz, kind = targets[index]
            if math.dist((tx, ty), current[:2]) <= 0.25:
                index += 1
                continue
            goal_z = tz if tz is not None else current[2]
            try:
                path = await self.navigator.apath(self.map_id, current, (tx, ty, goal_z))
            except NavigationError as exc:
                return None, {"reason": str(exc)}
            if tz is None and (path.status != "complete" or (kind == "goal" and not path.found)):
                hinted = await self._road_height_hint(tx, ty, current[2])
                if hinted is not None and abs(hinted - goal_z) > 0.1:
                    try:
                        retry = await self.navigator.apath(self.map_id, current, (tx, ty, hinted))
                    except NavigationError as exc:
                        return None, {"reason": str(exc)}
                    if retry.status == "complete" or (kind == "goal" and retry.found):
                        path = retry
            if (
                strict_road
                and kind == "road"
                and (
                    path.status != "complete"
                    or not path.points
                    or math.dist(path.points[-1][:2], (tx, ty)) > DEFAULT_ON_ROAD_DISTANCE
                )
            ):
                return combined, {"partial": True, "legs": legs, "blocked_at": [tx, ty]}
            if kind == "road" and path.status != "complete":
                if index < last_road_index and skipped < 2:
                    index += 1
                    skipped += 1
                    continue
                if path.found and index == last_road_index:
                    partial = True
                else:
                    return None, {"reason": path.reason or "no route along road"}
            elif kind == "goal":
                if not path.found:
                    return None, {"reason": path.reason or "no route to destination"}
                if path.status != "complete":
                    partial = True
            elif path.status != "complete":
                if path.found and index == last_road_index:
                    partial = True
                else:
                    return None, {"reason": path.reason or "no route along road"}
            points = list(path.points)
            if not points:
                index += 1
                continue
            if len(combined) == 1:
                points[0] = current
            for point in points:
                if math.dist(point[:2], combined[-1][:2]) > 0.05:
                    combined.append(point)
            current = combined[-1]
            legs += 1
            skipped = 0
            index += 1
            if partial and kind == "road":
                break
        return combined, {"partial": partial, "legs": legs}

    async def follow_road(
        self,
        heading: float | None = None,
        *,
        max_yards: float = 50.0,
        stop_at_junction: bool = True,
        segment: int | None = None,
    ) -> dict:
        """Follow the nearby road in one local direction.

        The heading is in radians, using the same convention as position
        orientation and movement packets. If omitted, the character's current
        facing is used. Following stops at the next junction by default; passing
        stop_at_junction=False continues along the straightest branch. A local
        segment ID selects a particular branch at a junction. Repeating a
        heading from the previous leg's endpoint continues in the same direction.
        """
        async with self._moving:
            if self.conn is None or self.position is None or self.map_id is None:
                return {"result": "failed", "reason": "not_in_world"}
            if self.dead and not self.ghost:
                return {"result": "failed", "reason": "dead"}
            if (
                isinstance(max_yards, bool)
                or not isinstance(max_yards, (int, float))
                or not math.isfinite(max_yards)
                or max_yards <= 0
            ):
                self.journal.record(
                    "road_failed",
                    action="follow",
                    reason="invalid_max_yards",
                    position=self.position.rounded(),
                )
                return {"result": "failed", "reason": "invalid_max_yards"}
            if heading is not None and (
                isinstance(heading, bool)
                or not isinstance(heading, (int, float))
                or not math.isfinite(heading)
            ):
                self.journal.record(
                    "road_failed",
                    action="follow",
                    reason="invalid_heading",
                    position=self.position.rounded(),
                )
                return {"result": "failed", "reason": "invalid_heading"}
            if self.navigator is None:
                self.journal.record(
                    "road_failed",
                    action="follow",
                    reason="no navigation service configured",
                    position=self.position.rounded(),
                )
                return {"result": "failed", "reason": "no navigation service configured"}
            desired_heading = (
                float(heading) if heading is not None else float(self.position.orientation)
            )
            if self._blocked_road is not None:
                blocked_map, blocked_heading, blocked_position, blocked_segment = self._blocked_road
                if (
                    self.map_id == blocked_map
                    and self.position.distance_to(blocked_position) <= DEFAULT_ON_ROAD_DISTANCE
                ):
                    if (
                        abs(math.remainder(desired_heading - blocked_heading, math.tau)) < 1e-4
                        and segment == blocked_segment
                    ):
                        return {
                            "result": "no_path",
                            "reason": "road_blocked",
                            "stopped": "road_blocked",
                            "road_distance": 0.0,
                            "requested_road_distance": float(max_yards),
                            "position": self.position.rounded(),
                        }
                else:
                    self._blocked_road = None
            trace = self.road_book.trace(
                self.map_id,
                self.position.x,
                self.position.y,
                desired_heading,
                max_yards=float(max_yards),
                stop_at_junction=stop_at_junction,
                segment=segment,
                continuation=self._road_continuation if heading is not None else None,
                with_continuation=True,
            )
            if not trace.get("found"):
                reason = trace.get("reason", "no_nearby_road")
                self.journal.record(
                    "road_failed",
                    action="follow",
                    reason=reason,
                    position=self.position.rounded(),
                )
                return {"result": "no_road", "reason": reason, "position": self.position.rounded()}
            if (
                trace["distance"] > DEFAULT_ON_ROAD_DISTANCE
                and math.dist(trace["points"][-1], trace["entry"]) <= 0.5
            ):
                self.journal.record(
                    "road_failed",
                    action="follow",
                    reason="road_loop",
                    position=self.position.rounded(),
                    segments=trace["segments"],
                )
                return {
                    "result": "no_path",
                    "reason": "road_loop",
                    "stopped": "loop",
                    "road_distance": 0.0,
                    "requested_road_distance": float(max_yards),
                    "planned_road_distance": trace["distance"],
                    "segments": trace["segments"],
                    "position": self.position.rounded(),
                }
            planned, info = await self._plan_road_movement(trace["points"], strict_road=True)
            if planned is None:
                reason = info.get("reason", "no route along road")
                self.journal.record(
                    "road_failed",
                    action="follow",
                    reason=reason,
                    position=self.position.rounded(),
                )
                return {"result": "no_path", "reason": reason, "position": self.position.rounded()}
            goal_position = Position(*planned[-1])
            requested = float(max_yards)
            self.journal.record(
                "road_started",
                action="follow",
                requested_road_yards=requested,
                planned_road_yards=trace["distance"],
                road_yards=trace["distance"],
                stopped=trace["stopped"],
                segments=trace["segments"],
                heading=round(desired_heading, 4),
            )
            start_position = self.position.rounded()
            result = await self._follow(planned, goal_position)
            stopped = trace["stopped"]
            start_progress = road_progress(
                trace["points"], start_position["x"], start_position["y"]
            )
            distance = round(
                max(
                    0.0,
                    road_progress(trace["points"], self.position.x, self.position.y)
                    - start_progress,
                ),
                2,
            )
            next_leg = trace["continuation"]
            if result["result"] == "arrived":
                if info.get("blocked_at"):
                    stopped = "road_blocked"
                    result.update(result="no_path", reason=stopped, blocked_at=info["blocked_at"])
                    self._blocked_road = (
                        self.map_id,
                        desired_heading,
                        Position(self.position.x, self.position.y, self.position.z),
                        segment,
                    )
                elif stopped == "max_yards":
                    result["result"] = "partial"
                elif stopped == "junction":
                    result["junction"] = trace.get("junction")
                if (
                    stopped != "road_blocked"
                    and next_leg is not None
                    and next_leg.near(self.map_id, self.position.x, self.position.y)
                ):
                    self._road_continuation = next_leg
                else:
                    self._road_continuation = None
                result["stopped"] = stopped
            else:
                self._road_continuation = None
            result.update(
                {
                    "road_distance": distance,
                    "requested_road_distance": requested,
                    "planned_road_distance": trace["distance"],
                    "segments": trace["segments"],
                    "entry": trace["entry"],
                    "start_distance": trace["start_distance"],
                }
            )
            self.journal.record(
                "road_finished",
                action="follow",
                result=result["result"],
                position=self.position.rounded(),
                road_yards=distance,
                requested_road_yards=requested,
                planned_road_yards=trace["distance"],
                stopped=result.get("stopped"),
                **({"blocked_at": info["blocked_at"]} if info.get("blocked_at") else {}),
            )
            self._travel_on_road_outcome(
                action="follow",
                result=result["result"],
                map_id=self.map_id,
                start=start_position,
                end=self.position.rounded(),
                road_distance=distance,
                segments=len(trace["segments"]),
                stopped=result.get("stopped"),
                junction=trace.get("junction") if result.get("stopped") == "junction" else None,
            )
            return result

    async def travel_road_to(
        self,
        x: float,
        y: float,
        z: float | None = None,
        *,
        max_yards: float | None = None,
    ) -> dict:
        """Travel along prebaked roads toward a world position.

        The character may begin off the road (for example at an innkeeper), walk
        to the nearest useful road, follow it, and leave it near the destination
        for the final off-road approach. A movement budget includes both off-road
        approaches and the movement along the road.
        """
        async with self._moving:
            if self.conn is None or self.position is None or self.map_id is None:
                return {"result": "failed", "reason": "not_in_world"}
            if self.dead and not self.ghost:
                return {"result": "failed", "reason": "dead"}
            invalid_xy = any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in (x, y)
            )
            invalid_z = z is not None and (
                isinstance(z, bool) or not isinstance(z, (int, float)) or not math.isfinite(z)
            )
            if invalid_xy or invalid_z:
                return {"result": "failed", "reason": "invalid_destination"}
            if max_yards is not None and (
                isinstance(max_yards, bool)
                or not isinstance(max_yards, (int, float))
                or not math.isfinite(max_yards)
                or max_yards <= 0
            ):
                return {"result": "failed", "reason": "invalid_max_yards"}
            goal = Position(float(x), float(y), 0.0 if z is None else float(z))
            current = self.position
            if math.hypot(x - current.x, y - current.y) <= 1.0 and (
                z is None or abs(z - current.z) <= 1.0
            ):
                return {"result": "arrived", "position": current.rounded()}
            if self.navigator is None:
                self.journal.record(
                    "road_failed",
                    action="travel",
                    reason="no navigation service configured",
                    position=current.rounded(),
                )
                return {"result": "failed", "reason": "no navigation service configured"}
            route = self.road_book.route(self.map_id, current.x, current.y, float(x), float(y))
            if not route.get("found"):
                reason = route.get("reason", "no_nearby_road")
                self.journal.record(
                    "road_failed",
                    action="travel",
                    goal=goal.rounded(),
                    reason=reason,
                    position=current.rounded(),
                )
                return {"result": "no_road", "reason": reason, "position": current.rounded()}
            road_points = [(float(p[0]), float(p[1])) for p in route["points"]]
            original_distance = float(route["distance"])
            offroad_goal = (float(x), float(y), None if z is None else float(z))
            start_position = current.rounded()
            planned, info = await self._plan_road_movement(road_points, offroad_goal=offroad_goal)
            if planned is None:
                reason = info.get("reason", "no route along road")
                self.journal.record(
                    "road_failed",
                    action="travel",
                    goal=goal.rounded(),
                    reason=reason,
                    position=current.rounded(),
                )
                return {"result": "no_path", "reason": reason, "position": current.rounded()}
            step_limited = False
            if max_yards is not None:
                limited, planned_distance = _limit_polyline(planned, float(max_yards))
                if planned_distance > float(max_yards) + 0.5:
                    planned = limited
                    step_limited = True
            self.journal.record(
                "road_started",
                action="travel",
                goal=goal.rounded(),
                road_yards=round(original_distance, 1),
                segments=len(route["segments"]),
                start_distance=route["start_distance"],
                goal_distance=route["goal_distance"],
            )
            result = await self._follow(planned, Position(*planned[-1]))
            if result["result"] == "arrived":
                distance_to_goal = math.hypot(self.position.x - x, self.position.y - y)
                if step_limited:
                    result["result"] = "partial"
                    result["stopped"] = "max_yards"
                    result["requested_goal"] = goal.rounded()
                    result["planned_path_yards"] = round(planned_distance, 1)
                    result["max_yards"] = round(float(max_yards), 1)
                    result["remaining_yards"] = round(
                        max(0.0, planned_distance - float(max_yards)), 1
                    )
                else:
                    if info.get("partial"):
                        result["result"] = "partial"
                    result["distance_to_goal"] = round(distance_to_goal, 2)
                    if result["result"] == "partial" and distance_to_goal <= ROAD_ARRIVAL_YARDS:
                        result["result"] = "arrived"
                        result["arrived_near"] = True
                    elif result["result"] == "arrived" and distance_to_goal > ROAD_ARRIVAL_YARDS:
                        result["result"] = "partial"
            result.update(
                {
                    "road_distance": round(original_distance, 1),
                    "road_segments": len(route["segments"]),
                    "start_distance": route["start_distance"],
                    "goal_distance": route["goal_distance"],
                    "entry": [
                        round(float(route["points"][0][0]), 2),
                        round(float(route["points"][0][1]), 2),
                    ],
                    "exit": [
                        round(float(road_points[-1][0]), 2),
                        round(float(road_points[-1][1]), 2),
                    ],
                }
            )
            self.journal.record(
                "road_finished",
                action="travel",
                result=result["result"],
                position=self.position.rounded(),
                road_yards=round(original_distance, 1),
                segments=len(route["segments"]),
            )
            self._travel_on_road_outcome(
                action="travel",
                result=result["result"],
                map_id=self.map_id,
                start=start_position,
                end=self.position.rounded(),
                road_distance=original_distance,
                segments=len(route["segments"]),
                entry=result.get("entry"),
                exit=result.get("exit"),
            )
            return result

    def _move_failed(self, goal: Position, result: str, reason: str) -> dict:
        self.journal.record("move_failed", to=goal.rounded(), result=result, reason=reason)
        return {"result": result, "reason": reason}

    async def _follow(self, points: list[tuple[float, float, float]], goal: Position) -> dict:
        """Run along `points` the way a real client reports it, so other clients see
        smooth movement: they move a running unit along its facing at run speed across
        the ground and place it on the terrain themselves. So the client
        - measures progress in x and y only (climbing does not slow a runner), and
        - starts with MSG_MOVE_START_FORWARD, which carries the initial facing,
        - sends MSG_MOVE_SET_FACING at the exact moment it turns a corner, with a
          heartbeat every 0.5 s on straight stretches.
        Path points closer than a corner (heading change under TURN_THRESHOLD) only
        carry the ground height and are not reported as turns."""
        assert self.conn is not None and self.position is not None
        route = [points[0]]
        for p in points[1:]:
            if math.dist(p[:2], route[-1][:2]) > 0.05:
                route.append(p)
        if len(route) < 2:
            return {"result": "arrived", "position": self.position.rounded()}
        if self.terrain_water and self.map_id is not None and not self.ghost:
            start, map_id = self.position, self.map_id
            blocked = await asyncio.to_thread(self.terrain_water.blocks_route, map_id, route)
            if (
                self.map_id != map_id
                or self.position is None
                or self.position.distance_to(start) > 1
            ):
                return self._move_failed(goal, "interrupted", "position changed before movement")
            if self.dead:
                return self._move_failed(goal, "failed", "dead")
            if blocked:
                return self._move_failed(goal, "no_path", DEEP_WATER_ROUTE)

        starts = [0.0]  # ground distance at which each segment starts
        for a, b in itertools.pairwise(route):
            starts.append(starts[-1] + math.dist(a[:2], b[:2]))
        total = starts[-1]

        def heading(i: int) -> float:
            (ax, ay, _), (bx, by, _) = route[i], route[i + 1]
            return math.atan2(by - ay, bx - ax) % (2 * math.pi)

        # Group segments into straight legs; a leg ends where the heading turns.
        legs: list[tuple[float, float]] = []  # (ground distance where it starts, facing)
        for i in range(len(route) - 1):
            h = heading(i)
            if not legs or _angle_between(h, legs[-1][1]) > TURN_THRESHOLD:
                legs.append((starts[i], h))

        def at(distance: float) -> Position:
            k = bisect.bisect_right(starts, distance) - 1
            k = max(0, min(len(route) - 2, k))
            seg = starts[k + 1] - starts[k]
            f = 0.0 if seg <= 0 else min(1.0, max(0.0, (distance - starts[k]) / seg))
            (ax, ay, az), (bx, by, bz) = route[k], route[k + 1]
            leg = bisect.bisect_right([d for d, _ in legs], distance) - 1
            return Position(
                ax + (bx - ax) * f, ay + (by - ay) * f, az + (bz - az) * f, legs[max(0, leg)][1]
            )

        guard, on_start = _route_guard.get()
        if guard and (reason := guard(route)):
            return {"result": "interrupted", "reason": reason, "position": self.position.rounded()}
        if on_start:
            on_start(route)
        self._move_interrupted = False
        self.journal.record(
            "move_started", to=goal.rounded(), distance=round(total, 1), turns=len(legs) - 1
        )
        self._sync_area_triggers()
        self.position = at(0.0)
        began = time.monotonic()
        progress = {"distance": 0.0, "time": began, "speed": self.run_speed}
        if guard:
            progress["route_check"] = (guard, starts, route)
        try:
            self.conn.send(packets.MSG_MOVE_START_FORWARD, self._movement(packets.MOVEFLAG_FORWARD))
            await self.conn.drain()
            self._sync_area_triggers()
            began = time.monotonic()
            progress["time"] = began
            return await self._run_route(legs, total, at, began, progress)
        except asyncio.CancelledError:
            # A cancelled caller must not leave the character running on the server.
            if not self.closed.is_set() and self._movement_flags & packets.MOVEFLAG_FORWARD:
                now = time.monotonic()
                distance = min(
                    total,
                    progress["distance"] + max(0.0, now - progress["time"]) * progress["speed"],
                )
                self.position = at(distance)
                self.conn.send(packets.MSG_MOVE_STOP, self._movement(packets.MOVEFLAG_NONE))
                self._sync_area_triggers()
                self.journal.record("move_cancelled", position=self.position.rounded())
            raise

    async def _run_route(self, legs, total, at, began, progress) -> dict:
        assert self.conn is not None and self.position is not None
        last_sent = began
        last_sample = 0.0
        next_leg = 1
        self._speed_changed.clear()

        async def wait_for_speed_or_timeout(delay: float) -> None:
            tasks = {
                asyncio.create_task(asyncio.sleep(delay)),
                asyncio.create_task(self._speed_changed.wait()),
            }
            try:
                _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        while True:
            now = time.monotonic()
            elapsed = max(0.0, now - progress["time"])
            distance = min(total, progress["distance"] + elapsed * progress["speed"])
            progress["distance"] = distance
            progress["time"] = now
            progress["speed"] = self.run_speed
            if distance >= total:
                self.position = at(total)
                break
            self._speed_changed.clear()
            # Wake for whichever comes first: the next corner, a heartbeat, or arrival.
            corner = legs[next_leg][0] if next_leg < len(legs) else total
            speed = max(self.run_speed, 0.001)
            delay = min(
                (corner - distance) / speed,
                (total - distance) / speed,
                max(0.0, last_sent + HEARTBEAT_INTERVAL_S - now),
            )
            await wait_for_speed_or_timeout(max(0.0, delay))
            if self._move_interrupted or self.closed.is_set():
                self.journal.record("move_interrupted", position=self.position.rounded())
                return {"result": "interrupted", "position": self.position.rounded()}
            now = time.monotonic()
            elapsed = max(0.0, now - progress["time"])
            distance = min(total, progress["distance"] + elapsed * progress["speed"])
            progress["distance"] = distance
            progress["time"] = now
            progress["speed"] = self.run_speed
            if distance >= total:
                self.position = at(total)
                break
            if next_leg < len(legs) and distance >= legs[next_leg][0] - 1e-6:
                # Report the turn from the corner itself, with the new facing.
                self.position = at(legs[next_leg][0])
                self.position.orientation = legs[next_leg][1]
                next_leg += 1
                opcode = packets.MSG_MOVE_SET_FACING
            else:
                self.position = at(distance)
                opcode = packets.MSG_MOVE_HEARTBEAT
            if check := progress.get("route_check"):
                guard, starts, route = check
                here = self.position
                remaining = [
                    (here.x, here.y, here.z),
                    *route[bisect.bisect_right(starts, distance) :],
                ]
                if reason := guard(remaining):
                    self.conn.send(packets.MSG_MOVE_STOP, self._movement(packets.MOVEFLAG_NONE))
                    await self.conn.drain()
                    self._sync_area_triggers()
                    self.journal.record("move_cancelled", position=here.rounded(), reason=reason)
                    return {"result": "interrupted", "reason": reason, "position": here.rounded()}
            self.conn.send(opcode, self._movement(packets.MOVEFLAG_FORWARD))
            await self.conn.drain()
            self._sync_area_triggers()
            if distance - last_sample >= 20:
                self.journal.record("move_sample", position=self.position.rounded())
                last_sample = distance
            last_sent = now

        self.conn.send(packets.MSG_MOVE_STOP, self._movement(packets.MOVEFLAG_NONE))
        await self.conn.drain()
        self._sync_area_triggers()
        self.journal.record("move_finished", position=self.position.rounded())
        return {"result": "arrived", "position": self.position.rounded()}
