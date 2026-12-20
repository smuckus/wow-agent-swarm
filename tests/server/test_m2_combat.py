"""Combat and looting, with an observer and the saved character as referees."""

import asyncio
import time

import pytest

from wowswarm.client.objects import F

pytestmark = pytest.mark.server


def test_warrior_kills_and_loots_a_starting_creature(world, query, gm, eventually):
    async def scenario(new_client):
        client = await new_client()
        observer = await new_client()
        # Test setup may inspect the database; the client's controls never do.
        spawn = query(
            "mangos",
            "SELECT position_x AS x, position_y AS y, position_z AS z "
            "FROM creature WHERE id = 6 AND map = 0 ORDER BY "
            "POW(position_x - %s, 2) + POW(position_y - %s, 2) LIMIT 1",
            client.position.x,
            client.position.y,
        )[0]
        assert (await client.move_to(**spawn))["result"] == "arrived"
        assert (await observer.move_to(**spawn))["result"] == "arrived"
        assert await client.wait_until(
            lambda: any(
                o.entry == 6 and o.fields.get(F.UNIT_HEALTH, 0) > 0
                for o in client.objects.objects.values()
            )
        )
        target = min(
            (
                o
                for o in client.objects.objects.values()
                if o.entry == 6 and o.fields.get(F.UNIT_HEALTH, 0) > 0
            ),
            key=lambda o: client.position.distance_to(o.current_position()),
        )
        pos = target.current_position()
        assert (await client.move_to(pos.x, pos.y, pos.z))["result"] == "arrived"
        await client.face(target.guid)
        await client.target(target.guid)
        assert (await client.attack(target.guid))["result"] == "started"
        deadline = time.monotonic() + 60
        while target.fields.get(F.UNIT_HEALTH) != 0 and time.monotonic() < deadline:
            # Movement follows a route; facing the enemy is an explicit policy choice.
            pos = target.current_position()
            if client.position.distance_to(pos) > 4:
                await client.move_to(pos.x, pos.y, pos.z)
            await client.face(target.guid)
            await asyncio.sleep(0.25)
        assert target.fields.get(F.UNIT_HEALTH) == 0, client.journal.query(["action_failed"])
        assert await observer.wait_until(
            lambda: (
                (o := observer.objects.get(target.guid)) is not None
                and o.fields.get(F.UNIT_HEALTH) == 0
            )
        )
        # A dead target stops moving; get within interaction distance for looting.
        pos = target.current_position()
        await client.move_to(pos.x, pos.y, pos.z)
        opened = await client.loot(target.guid)
        assert opened["result"] == "opened", opened
        gold, items = opened["gold"], list(opened["items"])
        assert gold or items, opened
        if gold:
            assert (await client.loot_money())["result"] == "collected"
        for item in items:
            assert (await client.loot_item(item["slot"]))["result"] == "stored"
        await client.release_loot()
        await client.sync()
        assert not client.journal.query(["unparsed", "client_error"])
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT xp, money FROM characters WHERE name = %s",
            client.character.name,
            check=lambda rows: bool(rows) and rows[0]["xp"] > 0 and rows[0]["money"] == gold,
            before=lambda: gm.execute("saveall"),
        )
        for item in items:
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT SUM(ii.count) AS count FROM character_inventory ci "
                "JOIN item_instance ii ON ii.guid = ci.item_guid "
                "JOIN characters c ON c.guid = ci.guid WHERE c.name = %s AND ii.item_id = %s",
                client.character.name,
                item["item"],
                check=lambda rows, item=item: (
                    bool(rows) and (rows[0]["count"] or 0) >= item["count"]
                ),
                before=lambda: gm.execute("saveall"),
            )
            assert rows[0]["count"] >= item["count"]

    world(scenario, timeout=180)


def test_cast_returns_the_servers_failure_reason(world):
    async def scenario(new_client):
        client = await new_client(class_="mage")
        assert 133 in client.spells  # Fireball, rank 1, supplied by the server
        # Fireball cannot be cast on a friendly target.
        result = await client.cast(133, client.guid)
        assert result["result"] == "failed", result
        assert result["reason"] == "bad_targets", result
        assert client.journal.query(["action_failed"])[-1]["reason"] == result["reason"]
        assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)


def test_mage_casts_a_known_spell_and_the_server_saves_its_aura(world, gm, eventually):
    async def scenario(new_client):
        client = await new_client(class_="mage")
        assert 168 in client.spells  # Frost Armor supplied by the server
        assert (await client.cast(168))["result"] == "launched"
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT a.spell FROM character_aura a JOIN characters c ON c.guid = a.guid "
            "WHERE c.name = %s AND a.spell = 168",
            client.character.name,
            before=lambda: gm.execute("saveall"),
        )
        assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)
