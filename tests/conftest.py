"""Shared fixtures. Tests marked `server` talk to a running server (scripts/server up).

They check real game state through authoritative sources only: the GM console
(SOAP) and the server databases (REQUIREMENTS.md R21).
"""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pymysql
import pytest

from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.gm import GMCommandError, SoapGM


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
    connections: dict[str, pymysql.connections.Connection] = {}

    def connect(name: str) -> pymysql.connections.Connection:
        if name not in connections:
            connections[name] = pymysql.connect(
                host=settings.host,
                port=settings.db_port,
                user=settings.db_user,
                password=settings.db_password,
                database=name,
                autocommit=True,
                cursorclass=pymysql.cursors.DictCursor,
            )
        connections[name].ping()
        return connections[name]

    yield connect
    for connection in connections.values():
        connection.close()


@pytest.fixture
def query(db) -> Callable[..., list[dict]]:
    """`query("realmd", "SELECT ... WHERE x = %s", value)` returns all rows."""

    def run(database: str, sql: str, *params) -> list[dict]:
        with db(database).cursor() as cursor:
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


def _check_movement_referee(
    settings: ServerSettings, accounts: list[str], log_start: int | None
) -> None:
    """The server runs its movement checks in log-only mode (server/config/mangosd.conf)
    and logs a verdict line naming the account for anything a real client could not do:
    moving too fast, teleporting, climbing walls, flying, skipping heartbeats and so on.
    No test character may cause one. Verdicts are made every 4 s and at disconnect."""
    path = _anticheat_log(settings)
    if not accounts or path is None or log_start is None:
        return
    time.sleep(1.5)  # disconnect verdicts
    with path.open("rb") as f:
        f.seek(log_start)
        new = f.read().decode(errors="replace")
    flagged = [
        line
        for line in new.splitlines()
        if "Cheat " in line and any(f"[{account}:" in line for account in accounts)
    ]
    if flagged:
        pytest.fail("the server's movement checks flagged this test:\n" + "\n".join(flagged))


@pytest.fixture
def temp_account(gm: SoapGM, eventually, settings) -> Iterator[Callable[..., str]]:
    """Create throwaway accounts (in the database by the time this returns); they are
    deleted after the test. The test fails if the server's movement checks flagged
    any of them (_check_movement_referee)."""
    created: list[str] = []
    log_start = _anticheat_log_size(settings)

    def create(password: str = "testpass") -> str:
        name = "T" + secrets.token_hex(6).upper()  # 13 characters; the limit is 16
        gm.execute(f"account create {name} {password}")
        created.append(name)
        eventually("realmd", "SELECT id FROM account WHERE username = %s", name)
        return name

    yield create
    try:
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


_SYLLABLES = ["ka", "lo", "mi", "ra", "te", "vu", "zo", "ne", "si", "da", "fe", "go"]


def random_character_name() -> str:
    return "".join(secrets.choice(_SYLLABLES) for _ in range(4)).capitalize()


@pytest.fixture
def world(settings, temp_account, tmp_path):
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

    def run(scenario, timeout: float = 120.0):
        async def main():
            created: list[HeadlessClient] = []

            async def new_client(
                name: str | None = None, *, before_login=None, **character
            ) -> HeadlessClient:
                account = temp_account()
                for attempt in range(5):
                    chosen = name or random_character_name()
                    client = HeadlessClient(
                        settings, account, "testpass", journal_path=tmp_path / f"{chosen}.jsonl"
                    )
                    created.append(client)
                    await client.connect()
                    try:
                        if before_login is not None:
                            # Authoritative fixture setup while the new character is offline.
                            await client.create_character(chosen, **character)
                            await asyncio.to_thread(before_login, chosen)
                        await client.enter_world(chosen, **character)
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
                for client in created:
                    await client.close()

        return asyncio.run(main())

    return run
