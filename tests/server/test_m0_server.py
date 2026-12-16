"""M0: the server runs, the GM console works, and the databases are reachable."""

from __future__ import annotations

import socket

import pytest

pytestmark = pytest.mark.server


@pytest.mark.parametrize("port_attr", ["realmd_port", "world_port"])
def test_game_ports_accept_connections(settings, port_attr):
    with socket.create_connection((settings.host, getattr(settings, port_attr)), timeout=3):
        pass


def test_gm_console_runs_commands(gm):
    output = gm.execute("server info")
    assert "uptime" in output.lower(), output


def test_realm_is_listed_for_the_world_server(query, settings):
    rows = query("realmd", "SELECT name, port, icon FROM realmlist")
    assert any(row["port"] == settings.world_port for row in rows), rows


def test_world_database_is_populated(query):
    (row,) = query("mangos", "SELECT COUNT(*) AS n FROM creature_template")
    assert row["n"] > 1000


def test_account_created_through_gm_is_in_the_database(temp_account, query):
    name = temp_account()
    rows = query("realmd", "SELECT id FROM account WHERE username = %s", name)
    assert len(rows) == 1


def test_gm_level_set_through_gm_is_in_the_database(gm, temp_account, eventually):
    name = temp_account()
    gm.execute(f"account set gmlevel {name} 3")
    eventually(
        "realmd",
        "SELECT aa.gmlevel FROM account a JOIN account_access aa ON aa.id = a.id "
        "WHERE a.username = %s",
        name,
        check=lambda rows: [row["gmlevel"] for row in rows] == [3],
    )


def test_saveall_succeeds(saveall):
    saveall()
