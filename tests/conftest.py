"""Shared fixtures. Tests marked `server` talk to a running server (scripts/server up).

They check real game state through authoritative sources only: the GM console
(SOAP) and the server databases (REQUIREMENTS.md R21).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pymysql
import pytest

from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.telemetry import publish, report_loop, snapshot
from wowswarm.config import ServerSettings
from wowswarm.gm import GMCommandError, SoapGM
from wowswarm.runtime import AgentTelemetry


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def settings() -> ServerSettings:
    return ServerSettings.from_env()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--long-scenarios",
        action="store_true",
        help="run the opt-in long gameplay scenarios",
    )
    parser.addoption(
        "--watch-scenario",
        action="store_true",
        help="attach the WoW viewer to the first character in each selected world test",
    )


def pytest_configure(config: pytest.Config) -> None:
    if (
        config.getoption("--watch-scenario")
        and config.getoption("numprocesses", default=0)
        and not os.environ.get("WOWSWARM_WATCH_TEST")
    ):
        raise pytest.UsageError(
            "parallel --watch-scenario requires WOWSWARM_WATCH_TEST=<node-id substring>"
        )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    server_items = []
    long_scenarios = config.getoption("--long-scenarios")
    for item in items:
        if item.get_closest_marker("long_scenario") and not long_scenarios:
            item.add_marker(pytest.mark.skip(reason="use --long-scenarios"))
        elif item.get_closest_marker("server"):
            server_items.append(item)
    if not server_items:
        return
    s = ServerSettings.from_env()
    problem = None
    if not _port_open(s.host, s.soap_port):
        problem = f"no server at {s.host}:{s.soap_port} (scripts/server up)"
    elif not (s.admin_account and s.admin_password):
        problem = "WOWSWARM_ADMIN_ACCOUNT / WOWSWARM_ADMIN_PASSWORD not set"
    if problem is None:
        return
    if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
        raise pytest.UsageError(f"server tests required but {problem}")
    skip = pytest.mark.skip(reason=problem)
    for item in server_items:
        item.add_marker(skip)


@pytest.fixture(scope="session")
def gm(settings: ServerSettings) -> SoapGM:
    """Run a GM command and get its output: `gm("server info")`."""
    return SoapGM(
        settings.host, settings.soap_port, settings.admin_account, settings.admin_password
    )


@pytest.fixture(scope="session")
def db(settings: ServerSettings) -> Iterator[Callable[[str], pymysql.connections.Connection]]:
    """`db("realmd")` gives an autocommit connection to that database (realmd, characters,
    mangos, logs). Rows come back as dicts."""
    connection: pymysql.connections.Connection | None = None
    lock = threading.RLock()

    def connect(name: str) -> pymysql.connections.Connection:
        nonlocal connection
        with lock:
            if connection is None:
                connection = pymysql.connect(
                    host=settings.host,
                    port=settings.db_port,
                    user=settings.db_user,
                    password=settings.db_password,
                    database=name,
                    autocommit=True,
                    cursorclass=pymysql.cursors.DictCursor,
                )
            else:
                connection.select_db(name)
            connection.ping()
            return connection

    connect.lock = lock

    yield connect
    if connection is not None:
        with lock:
            connection.close()


@pytest.fixture
def query(db) -> Callable[..., list[dict]]:
    """`query("realmd", "SELECT ... WHERE x = %s", value)` returns all rows."""

    def run(database: str, sql: str, *params) -> list[dict]:
        with db.lock, db(database).cursor() as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall())

    return run


@pytest.fixture
def eventually(query) -> Callable[..., list[dict]]:
    """Poll a query until `check(rows)` holds and return the rows; fail after `timeout`.
    `before` runs ahead of each attempt.

    The server writes many changes to its databases asynchronously, so a row can appear
    a moment after the GM command that caused it has returned.
    """

    def run(
        database: str,
        sql: str,
        *params,
        check: Callable[[list[dict]], bool] = bool,
        timeout: float = 10.0,
        before: Callable[[], object] | None = None,
    ) -> list[dict]:
        deadline = time.monotonic() + timeout
        while True:
            if before is not None:
                before()  # e.g. saveall: flush what the server has handled by now
            rows = query(database, sql, *params)
            if check(rows):
                return rows
            if time.monotonic() > deadline:
                pytest.fail(f"after {timeout}s, {sql!r} {params!r} still returns {rows!r}")
            time.sleep(0.2)

    return run


@pytest.fixture
def saveall(gm: SoapGM) -> Callable[[], None]:
    """Flush online characters to the database before asserting on it."""
    return lambda: gm.execute("saveall")


def _anticheat_log(settings: ServerSettings) -> Path | None:
    if not settings.data_dir:
        return None
    path = Path(settings.data_dir) / "mangosd" / "logs" / "Anticheat.log"
    return path if path.exists() else None


def _anticheat_log_size(settings: ServerSettings) -> int | None:
    path = _anticheat_log(settings)
    return path.stat().st_size if path else None


def _physical_movement_cheat(line: str) -> bool:
    if "Cheat " not in line:
        return False
    verdict = line.split("Cheat ", 1)[1].split(",", 1)[0]
    return any(item and not item.startswith("Botting(") for item in verdict.split("/"))


def _check_movement_referee(
    settings: ServerSettings, accounts: list[str], log_start: int | None
) -> None:
    """The server runs its movement checks in log-only mode (server/config/mangosd.conf)
    and logs a verdict line naming the account for anything a real client could not do:
    moving too fast, teleporting, climbing walls, flying, skipping heartbeats and so on.
    No test character may cause one. Verdicts are made every 4 s and at disconnect.

    The Botting heuristic is excluded: it flags a low turn-packet ratio over five
    minutes, which an intentionally scripted path follower cannot satisfy. The
    physical movement checks still apply to every character."""
    path = _anticheat_log(settings)
    if not accounts or path is None or log_start is None:
        return
    time.sleep(1.5)  # disconnect verdicts
    with path.open("rb") as f:
        f.seek(log_start)
        new = f.read().decode(errors="replace")
    flagged = []
    for line in new.splitlines():
        if _physical_movement_cheat(line) and any(f"[{account}:" in line for account in accounts):
            flagged.append(line)
    if flagged:
        pytest.fail("the server's movement checks flagged this test:\n" + "\n".join(flagged))


@pytest.fixture
def temp_account(gm: SoapGM, eventually, settings, query) -> Iterator[Callable[..., str]]:
    """Create throwaway accounts (in the database by the time this returns); they are
    deleted after the test. The test fails if the server's movement checks flagged
    any of them (_check_movement_referee)."""
    created: list[str] = []
    account_ids: list[int] = []
    audit = os.environ.get("WOWSWARM_PHASE2_AUDIT") == "1"
    log_start = _anticheat_log_size(settings)

    def create(password: str = "testpass") -> str:
        name = "T" + secrets.token_hex(6).upper()  # 13 characters; the limit is 16
        gm.execute(f"account create {name} {password}")
        created.append(name)
        rows = eventually("realmd", "SELECT id FROM account WHERE username = %s", name)
        if audit:
            account_ids.append(rows[0]["id"])
        return name

    yield create
    character_guids = []
    try:
        if audit:
            for account_id in account_ids:
                character_guids.extend(
                    row["guid"]
                    for row in query(
                        "characters", "SELECT guid FROM characters WHERE account = %s", account_id
                    )
                )
        _check_movement_referee(settings, created, log_start)
    finally:
        # R28: a referee failure must not prevent disposal of test money/items.
        failed = []
        for name in created:
            # A character that just disconnected can stay in the world for a moment.
            deadline = time.monotonic() + 15
            while True:
                try:
                    gm.execute(f"account delete {name}")
                    break
                except GMCommandError:
                    if time.monotonic() > deadline:
                        failed.append(name)
                        break
                    time.sleep(1)
        if failed:
            pytest.fail(f"could not remove temporary accounts: {', '.join(failed)}")
        if audit:
            for account in created:
                eventually(
                    "realmd",
                    "SELECT id FROM account WHERE username = %s",
                    account,
                    check=lambda rows: not rows,
                )
            for guid in character_guids:
                for table, predicate, params in (
                    ("characters", "guid = %s", (guid,)),
                    ("item_instance", "owner_guid = %s", (guid,)),
                    ("mail", "sender_guid = %s OR receiver_guid = %s", (guid, guid)),
                    ("auction", "seller_guid = %s OR buyer_guid = %s", (guid, guid)),
                ):
                    eventually(
                        "characters",
                        f"SELECT 1 FROM {table} WHERE {predicate}",
                        *params,
                        check=lambda rows: not rows,
                    )


_SYLLABLES = ["ka", "lo", "mi", "ra", "te", "vu", "zo", "ne", "si", "da", "fe", "go"]


def random_character_name() -> str:
    return "".join(secrets.choice(_SYLLABLES) for _ in range(4)).capitalize()


def _viewer_request(dashboard: str, guid: int | None = None) -> dict:
    request = Request(f"{dashboard.rstrip('/')}/api/viewer")
    if guid is not None:
        request = Request(
            f"{request.full_url}/attach",
            data=json.dumps({"guid": str(guid)}).encode(),
            headers={"Content-Type": "application/json"},
        )
    with urlopen(request, timeout=2) as response:
        return json.load(response)


async def _watch_first_character(client: HeadlessClient, dashboard: str) -> None:
    await publish(dashboard, snapshot(client))
    # The bridge polls the roster independently of telemetry ingestion.
    for attempt in range(10):
        try:
            view = await asyncio.to_thread(_viewer_request, dashboard, client.guid)
            break
        except (HTTPError, OSError) as exc:
            if not isinstance(exc, HTTPError) or exc.code not in (404, 503) or attempt == 9:
                print(f"Viewer attach unavailable; continuing without camera: {exc}", flush=True)
                return
            await asyncio.sleep(0.5)

    status = view
    try:
        async with asyncio.timeout(20):
            while True:
                status = await asyncio.to_thread(_viewer_request, dashboard)
                if not status.get("viewer_connected"):
                    print("Viewer is offline; continuing without camera.", flush=True)
                    return
                if status.get("guid") == str(client.guid):
                    if status.get("status") == "attached":
                        break
                    if status.get("status") == "failed":
                        print(
                            f"Viewer attach failed; continuing without camera: "
                            f"{status.get('error')}",
                            flush=True,
                        )
                        return
                await asyncio.sleep(0.25)
    except TimeoutError:
        print(
            f"Viewer did not attach to {client.character.name}; "
            f"continuing without camera: {status}",
            flush=True,
        )
        return

    print(f"Watching {client.character.name} in WoW. Scenario starts in 10 seconds.", flush=True)
    await asyncio.sleep(10)


async def _watch_map_changes(client: HeadlessClient, dashboard: str) -> None:
    """Reattach the viewer after a loading screen when a map change occurs."""
    last_map = client.map_id
    while not client.closed.is_set():
        await asyncio.sleep(0.25)
        if client.map_id is None or client.map_id == last_map:
            continue
        last_map = client.map_id
        # Give the viewer client time to finish its loading screen and the
        # dashboard roster time to publish the new map.
        await asyncio.sleep(0.5)
        try:
            await publish(dashboard, snapshot(client))
            current = await asyncio.to_thread(_viewer_request, dashboard)
        except (HTTPError, OSError):
            continue
        if not current.get("viewer_connected"):
            continue
        agent = current.get("agent")
        if (
            agent
            and client.character is not None
            and agent.lower() != client.character.name.lower()
            and current.get("status") == "attached"
        ):
            continue
        try:
            await asyncio.to_thread(_viewer_request, dashboard, client.guid)
        except (HTTPError, OSError):
            continue
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                status = await asyncio.to_thread(_viewer_request, dashboard)
            except (HTTPError, OSError):
                break
            if not status.get("viewer_connected"):
                break
            if status.get("guid") == str(client.guid) and status.get("status") == "attached":
                print(
                    f"Reattached viewer to {client.character.name} after map change.",
                    flush=True,
                )
                break
            if status.get("guid") == str(client.guid) and status.get("status") == "failed":
                break
            await asyncio.sleep(0.25)


@pytest.fixture
def world(settings, gm, temp_account, tmp_path, pytestconfig):
    """Run an async scenario with headless clients on the live server:

        def test_x(world):
            async def scenario(new_client):
                a = await new_client()          # fresh account + character, in the world
                ...
            world(scenario)

    Each client gets its own throwaway account and a journal under `tmp_path`;
    all clients are disconnected when the scenario ends.
    """
    if not settings.client_dir:
        pytest.skip("WOWSWARM_CLIENT_DIR is needed for the login integrity proof")

    watch_target = os.environ.get("WOWSWARM_WATCH_TEST")
    current_test = os.environ.get("PYTEST_CURRENT_TEST", "")
    watch = pytestconfig.getoption("--watch-scenario") and (
        not watch_target or watch_target in current_test
    )
    dashboard = settings.dashboard_url
    benchmark_telemetry = dashboard and (
        os.environ.get("WOWSWARM_PHASE2_PREFLIGHT") == "1"
        or os.environ.get("WOWSWARM_PHASE2_SCORE") == "1"
    )
    if watch and not dashboard:
        pytest.fail("--watch-scenario needs a configured dashboard")

    def run(scenario, timeout: float = 120.0):
        async def main():
            created: list[HeadlessClient] = []
            reports: list[asyncio.Task] = []
            watchers: list[asyncio.Task] = []
            telemetry = AsyncExitStack()

            async def new_client(
                name: str | None = None,
                *,
                account: str | None = None,
                password: str = "testpass",
                reconnect: bool = False,
                watch_client: bool = False,
                before_login=None,
                gm_speed: float | None = None,
                travel_knowledge_path: str | Path | None = None,
                **character,
            ) -> HeadlessClient:
                selected_account = account or temp_account()
                if gm_speed is not None and not 1.0 <= float(gm_speed) <= 100.0:
                    raise ValueError("gm_speed must be between 1 and 100")
                if gm_speed is not None:
                    # .modify speed is an in-game GM command and requires Basic
                    # Admin for the 100x cap. Disposable accounts are deleted at
                    # teardown, so the temporary permission cannot persist.
                    gm.execute(f"account set gmlevel {selected_account} 4")
                for attempt in range(5):
                    chosen = name or random_character_name()
                    journal_name = f"{chosen}-reconnect" if reconnect else chosen
                    client = HeadlessClient(
                        settings,
                        selected_account,
                        password,
                        journal_path=tmp_path / f"{journal_name}.jsonl",
                        travel_knowledge_path=travel_knowledge_path,
                    )
                    created.append(client)
                    await client.connect()
                    try:
                        if not reconnect:
                            # Authoritative fixture setup while the new character is offline.
                            await client.create_character(chosen, **character)
                        if before_login is not None:
                            await asyncio.to_thread(before_login, chosen)
                        await client.enter_world(chosen, **character)
                        if gm_speed is not None:
                            await client.say(f".modify speed {float(gm_speed):g}")
                            assert await client.wait_until(
                                lambda client=client, gm_speed=gm_speed: (
                                    client.run_speed >= 7.0 * float(gm_speed) * 0.98
                                ),
                                timeout=30.0,
                            ), client.run_speed
                        if benchmark_telemetry:
                            await telemetry.enter_async_context(
                                AgentTelemetry.session(client, dashboard)
                            )
                        if watch:
                            if not benchmark_telemetry:
                                reports.append(asyncio.create_task(report_loop(client, dashboard)))
                            if not watchers or watch_client:
                                await _watch_first_character(client, dashboard)
                                watchers.append(
                                    asyncio.create_task(
                                        _watch_map_changes(client, dashboard),
                                        name="viewer-map-watch",
                                    )
                                )
                        return client
                    except ClientError as exc:
                        # Random names can hit the server's reserved or profane name lists.
                        if name or "NAME" not in str(exc) or attempt == 4:
                            raise
                        await client.close()
                raise AssertionError("unreachable")

            try:
                return await asyncio.wait_for(scenario(new_client), timeout)
            finally:
                for task in (*reports, *watchers):
                    task.cancel()
                await asyncio.gather(*reports, *watchers, return_exceptions=True)
                await telemetry.aclose()
                for client in created:
                    await client.close()

        return asyncio.run(main())

    return run
