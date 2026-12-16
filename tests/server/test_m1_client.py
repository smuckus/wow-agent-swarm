"""M1: a headless client logs in, sees nearby objects, moves and uses /say, and its
journal records what it observed. Assertions use the server databases, the GM
console or a second client as an observer, never the client's own word alone."""

from __future__ import annotations

import asyncio
import secrets

import pytest

from wowswarm.client.auth import AuthError, login
from wowswarm.client.journal import Journal

pytestmark = pytest.mark.server


def test_wrong_password_is_refused(settings, temp_account):
    account = temp_account()
    with pytest.raises(AuthError, match="unknown account|incorrect password"):
        asyncio.run(
            login(settings.host, settings.realmd_port, account, "not-it", settings.client_dir)
        )


def test_client_enters_world_and_the_server_marks_it_online(world, eventually):
    async def scenario(new_client):
        client = await new_client()
        return client.character.name

    name = world(scenario)
    # The character exists; after the client disconnected the server takes it offline.
    eventually(
        "characters",
        "SELECT online FROM characters WHERE name = %s",
        name,
        check=lambda rows: rows == [{"online": 0}],
        timeout=30,
    )


def test_online_while_connected(world, eventually):
    async def scenario(new_client):
        client = await new_client()
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE name = %s",
            client.character.name,
            check=lambda rows: rows == [{"online": 1}],
        )

    world(scenario)


def test_client_sees_the_creatures_spawned_around_it(world, query):
    async def scenario(new_client):
        client = await new_client()
        await client.wait_until(
            lambda: all(o.get("name") for o in client.nearby(40) if o["type"] == "creature"),
            timeout=10,
        )
        return client.map_id, client.position, client.nearby(40)

    map_id, pos, seen = world(scenario)
    spawned = query(
        "mangos",
        "SELECT DISTINCT c.id AS entry, t.name FROM creature c "
        "JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = %s AND POW(c.position_x - %s, 2) + POW(c.position_y - %s, 2) < 400",
        map_id,
        pos.x,
        pos.y,
    )
    names = {row["entry"]: row["name"] for row in spawned}
    seen_creatures = {o["entry"]: o.get("name") for o in seen if o["type"] == "creature"}

    assert names, "the world database has no creatures near the start point"
    assert set(names) & set(seen_creatures), (names, seen_creatures)
    for entry, name in seen_creatures.items():
        if entry in names:
            assert name == names[entry]


def test_movement_is_accepted_by_the_server(world, gm, eventually):
    async def scenario(new_client):
        client = await new_client()
        p = client.position
        result = await client.move_to(p.x + 5, p.y + 2, p.z, pathfind=False)
        assert result["result"] == "arrived"

        def saved_at_target(rows):
            return (
                bool(rows)
                and abs(rows[0]["x"] - client.position.x) < 0.5
                and abs(rows[0]["y"] - client.position.y) < 0.5
            )

        # Movement has no reply to wait for: save and read until the stop shows up.
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT position_x AS x, position_y AS y FROM characters WHERE name = %s",
            client.character.name,
            check=saved_at_target,
            before=lambda: gm.execute("saveall"),
        )

    world(scenario)


def test_say_is_heard_by_a_nearby_client(world):
    token = f"hello {secrets.token_hex(4)}"

    async def scenario(new_client):
        speaker = await new_client()
        listener = await new_client()
        await speaker.say(token)
        heard = await listener.wait_until(
            lambda: any(e["message"] == token for e in listener.journal.query(["chat"])), 5
        )
        assert heard, listener.journal.query(["chat"])
        (event,) = [e for e in listener.journal.query(["chat"]) if e["message"] == token]
        return speaker.character.name, event

    speaker_name, event = world(scenario)
    assert event["chat_type"] == "say"
    assert event["sender"] == speaker_name


def test_movement_is_seen_by_another_client(world):
    async def scenario(new_client):
        mover = await new_client()
        watcher = await new_client()
        p = mover.position
        await mover.move_to(p.x + 4, p.y - 3, p.z, pathfind=False)

        def seen_at_target():
            for o in watcher.nearby(40):
                if o.get("name") == mover.character.name:
                    q = o["position"]
                    return (
                        abs(q["x"] - mover.position.x) < 0.5
                        and abs(q["y"] - mover.position.y) < 0.5
                    )
            return False

        assert await watcher.wait_until(seen_at_target, 5)

    world(scenario)


def test_journal_file_records_the_session(world, tmp_path):
    async def scenario(new_client):
        client = await new_client()
        await client.wait_until(lambda: client.journal.query(["identified"]), 10)
        await client.say("journal check")
        return client.character.name

    name = world(scenario)
    events = Journal.load(tmp_path / f"{name}.jsonl")
    kinds = [e["kind"] for e in events]
    assert kinds[:3] == ["connected", "character_created", "entered_world"]
    assert "appeared" in kinds and "identified" in kinds
    assert {"kind": "said", "message": "journal check"}.items() <= next(
        e for e in events if e["kind"] == "said"
    ).items()
    assert not [e for e in events if e["kind"] in ("unparsed", "client_error")]
