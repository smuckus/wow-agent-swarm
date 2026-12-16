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


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    server_items = [item for item in items if item.get_closest_marker("server")]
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

    The server writes many changes to its databases asynchronously, so a row can appear
    a moment after the GM command that caused it has returned.
    """

    def run(
        database: str,
        sql: str,
        *params,
        check: Callable[[list[dict]], bool] = bool,
        timeout: float = 10.0,
    ) -> list[dict]:
        deadline = time.monotonic() + timeout
        while True:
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


@pytest.fixture
def temp_account(gm: SoapGM, eventually) -> Iterator[Callable[..., str]]:
    """Create throwaway accounts (in the database by the time this returns); they are
    deleted after the test."""
    created: list[str] = []

    def create(password: str = "testpass") -> str:
        name = "T" + secrets.token_hex(6).upper()  # 13 characters; the limit is 16
        gm.execute(f"account create {name} {password}")
        created.append(name)
        eventually("realmd", "SELECT id FROM account WHERE username = %s", name)
        return name

    yield create
    for name in created:
        # A character that just disconnected can stay in the world for a moment.
        deadline = time.monotonic() + 15
        while True:
            try:
                gm.execute(f"account delete {name}")
                break
            except GMCommandError:
                if time.monotonic() > deadline:
                    break
                time.sleep(1)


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

            async def new_client(name: str | None = None, **character) -> HeadlessClient:
                account = temp_account()
                for attempt in range(5):
                    chosen = name or random_character_name()
                    client = HeadlessClient(
                        settings, account, "testpass", journal_path=tmp_path / f"{chosen}.jsonl"
                    )
                    created.append(client)
                    await client.connect()
                    try:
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
