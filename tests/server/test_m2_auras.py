"""Observe, refresh and remove real auras using only the player interface."""

import asyncio

import pytest

from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server

FROST_ARMOR = 168
FIREBALL = 133
CHILLED = 6136
NET = 12024
ESCAPE_ARTIST = 20589


async def matching(stream, kinds, guid, spell, *, timeout=30):
    kinds = (kinds,) if isinstance(kinds, str) else kinds
    async with asyncio.timeout(timeout):
        async for event in stream:
            if (
                event.kind in kinds
                and event.data["guid"] == guid
                and event.data["aura"]["spell"] == spell
            ):
                return event.data["aura"]
    pytest.fail(f"missing {kinds} for spell {spell}")


async def cast_when_ready(player, spell, target=None):
    async with asyncio.timeout(4):
        while True:
            result = await player.cast(spell, target)
            if result.get("reason") != "not_ready":
                assert result["result"] == "launched", result
                return
            await asyncio.sleep(0.25)


@pytest.fixture
def trapper_approach(settings, query, eventually):
    # Start outside aggro range, including during the viewer attach countdown.
    # Neither the packet interface nor the reaction receives this database row.
    spawn = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z FROM creature "
        "WHERE map = 0 AND id = 504 ORDER BY POW(position_x + 9830, 2) "
        "+ POW(position_y - 90, 2) LIMIT 1",
    )[0]
    navigator = Navigator(settings.navigation_url)

    def floor_at(offset):
        return navigator.nearest(
            0, (spawn["x"] + offset, spawn["y"], spawn["z"]), search=(6, 15, 6)
        )

    def prepare(name, *, scored=False):
        # Keep the unscored aura probe on the same side of the hill as the Trapper.
        floor = floor_at(55 if scored else 23)
        assert floor is not None
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        resources = "" if scored else "health = 65535, power1 = 65535, "
        query(
            "characters",
            f"UPDATE characters SET level = 18, {resources}"
            "position_x = %s, position_y = %s, position_z = %s WHERE name = %s",
            *floor,
            name,
        )

    return prepare


def test_own_buff_and_hostile_debuffs_are_observed_at_game_speed(
    world, trapper_approach, eventually, saveall, *, scored=False
):
    async def saved_aura(client, spell, present):
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell FROM character_aura WHERE guid = %s AND spell = %s",
            client.guid,
            spell,
            before=saveall,
            check=lambda rows: bool(rows) is present,
        )

    async def scenario(new_client):
        client = await new_client(
            race="gnome",
            class_="mage",
            before_login=lambda name: trapper_approach(name, scored=scored),
        )
        player = PlayerAPI(client)
        self_guid = player.snapshot()["character"]["guid"]

        async with player.observe_events(
            ("aura_observed", "aura_applied", "aura_refreshed", "aura_removed")
        ) as stream:
            await cast_when_ready(player, FROST_ARMOR)
            armor = await matching(stream, "aura_applied", self_guid, FROST_ARMOR)
            assert armor["helpful"] and armor["cancelable"] and armor["applications"] == 1
            assert armor["remaining_ms"] > 0
            assert armor["stacks"] == 1
            await cast_when_ready(player, FROST_ARMOR)
            refreshed = await matching(stream, "aura_refreshed", self_guid, FROST_ARMOR)
            assert refreshed["remaining_ms"] > 0
            await saved_aura(client, FROST_ARMOR, True)

            assert (await player.cancel_aura(FROST_ARMOR))["result"] == "removed"
            await matching(stream, "aura_removed", self_guid, FROST_ARMOR)
            await saved_aura(client, FROST_ARMOR, False)
            await cast_when_ready(player, FROST_ARMOR)
            await matching(stream, "aura_applied", self_guid, FROST_ARMOR)
            await saved_aura(client, FROST_ARMOR, True)

            def nearest_trapper():
                return next(
                    (
                        unit
                        for unit in player.snapshot(radius=75)["nearby"]
                        if unit.get("name") == "Defias Trapper" and unit["alive"]
                    ),
                    None,
                )

            assert await client.wait_until(nearest_trapper)
            unit = nearest_trapper()
            enemy_guid = int(unit["guid"], 16)
            position = unit["position"]
            async with player.observe_events(("aura_applied", "aura_removed")) as roots:
                if scored:
                    for _ in range(3):
                        current = next(
                            row
                            for row in player.snapshot(radius=80)["nearby"]
                            if int(row["guid"], 16) == enemy_guid and row["alive"]
                        )
                        if current["distance"] > 22:
                            position = current["position"]
                            moved = await player.move_to(
                                position["x"],
                                position["y"],
                                position["z"],
                                max_yards=current["distance"] - 20,
                            )
                            assert moved["result"] in {"partial", "arrived"}, moved
                        assert (await player.face(enemy_guid))["result"] == "sent"
                        cast = await player.cast(FIREBALL, enemy_guid)
                        if cast["result"] == "launched":
                            break
                        assert cast["reason"] in {"out_of_range", "not_ready"}, cast
                        await asyncio.sleep(0.3)
                    else:
                        pytest.fail("could not pull the observed Trapper")
                else:
                    if unit["distance"] > 30:
                        result = await player.move_to(
                            position["x"],
                            position["y"],
                            position["z"],
                            max_yards=max(1.0, unit["distance"] - 27.0),
                        )
                        assert result["result"] in ("arrived", "partial"), result
                        await asyncio.sleep(1)
                    assert (await player.face(enemy_guid))["result"] == "sent"
                    await cast_when_ready(player, FIREBALL, enemy_guid)
                net = await matching(roots, "aura_applied", self_guid, NET)
                assert not net["helpful"] and not net["cancelable"]
                assert net["remaining_ms"] > 0
                assert (await player.cancel_aura(NET))["reason"] == "not_cancelable"
                await cast_when_ready(player, ESCAPE_ARTIST)
                await matching(roots, "aura_removed", self_guid, NET)

            chilled = await matching(
                stream, ("aura_applied", "aura_observed"), unit["guid"], CHILLED
            )
            assert not chilled["helpful"] and chilled["remaining_ms"] is None
            assert not any(aura["spell"] == NET for aura in player.auras())
            await saved_aura(client, NET, False)
            assert not player.events(("unparsed", "client_error"))

    world(scenario)
