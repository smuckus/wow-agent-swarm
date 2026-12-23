"""Spend a level-10 talent point through the server's real talent protocol."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server

IMPROVED_HEROIC_STRIKE = 124
IMPROVED_HEROIC_STRIKE_SPELL = 12282
RESPEC_COST = 10000


async def talent_points(player: PlayerAPI, available: int) -> dict:
    async with asyncio.timeout(10):
        while True:
            points = player.snapshot()["talent_points"]
            if points["available_points"] == available:
                return points
            await asyncio.sleep(0.05)


@pytest.fixture
def warrior_talent_start(db, eventually):
    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        with db("characters").cursor() as cursor:
            cursor.execute("UPDATE characters SET level = 10 WHERE name = %s", (name,))

    return prepare


def test_warrior_spends_a_talent_point(
    world, warrior_talent_start, eventually, saveall, *, scored=False
):
    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=warrior_talent_start)
        player = PlayerAPI(client)
        assert await talent_points(player, 1) == {
            "available_points": 1,
            "spent_points": 0,
            "total_points": 1,
        }

        tree = player.talents()
        assert tree["class"] == "warrior"
        assert [tab["name"] for tab in tree["tabs"]] == ["Arms", "Fury", "Protection"]
        arms = tree["tabs"][0]
        hero = next(talent for talent in arms["talents"] if talent["id"] == IMPROVED_HEROIC_STRIKE)
        assert hero["name"] == "Improved Heroic Strike"
        assert hero["max_rank"] == 3 and hero["current_rank"] == 0
        assert hero["can_learn"] is True and hero["blocked_reasons"] == []
        assert hero["ranks"][0]["spell"] == IMPROVED_HEROIC_STRIKE_SPELL
        assert hero["ranks"][0]["description"]
        assert any(
            "not_enough_points_in_tree" in talent["blocked_reasons"]
            for tab in tree["tabs"]
            for talent in tab["talents"]
        )

        learned = await player.learn_talent(IMPROVED_HEROIC_STRIKE)
        assert learned["result"] == "learned", learned
        assert learned["talent"] == IMPROVED_HEROIC_STRIKE
        assert learned["name"] == "Improved Heroic Strike"
        assert learned["rank"] == 1 and learned["max_rank"] == 3
        assert learned["spell"] == IMPROVED_HEROIC_STRIKE_SPELL
        assert learned["effect"] and learned["available_points"] == 0

        assert player.snapshot()["talent_points"] == {
            "available_points": 0,
            "spent_points": 1,
            "total_points": 1,
        }
        assert any(spell["id"] == IMPROVED_HEROIC_STRIKE_SPELL for spell in player.spellbook())
        refreshed = player.talents()
        refreshed_hero = next(
            talent
            for tab in refreshed["tabs"]
            for talent in tab["talents"]
            if talent["id"] == IMPROVED_HEROIC_STRIKE
        )
        assert refreshed_hero["current_rank"] == 1 and refreshed_hero["spent_points"] == 1
        assert refreshed_hero["can_learn"] is False
        assert "no_talent_points" in refreshed_hero["blocked_reasons"]
        denied = await player.learn_talent(IMPROVED_HEROIC_STRIKE)
        assert denied["result"] == "failed" and denied["reason"] == "no_talent_points"

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell, active, disabled FROM character_spell WHERE guid = %s AND spell = %s",
            client.guid,
            IMPROVED_HEROIC_STRIKE_SPELL,
            check=lambda rows: rows == [{"spell": 12282, "active": 1, "disabled": 0}],
            before=saveall,
        )
        assert player.events(("talent_learned",))[-1]["spell"] == IMPROVED_HEROIC_STRIKE_SPELL
        if scored:
            await client.reconnect()
            assert await talent_points(player, 0) == {
                "available_points": 0,
                "spent_points": 1,
                "total_points": 1,
            }
            assert any(spell["id"] == IMPROVED_HEROIC_STRIKE_SPELL for spell in player.spellbook())
        assert not player.events(("unparsed", "client_error"))

    world(scenario)


@pytest.fixture
def at_warrior_trainer(query, eventually):
    spawn = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = 'Lyria Du Lac' AND c.map = 0 LIMIT 1",
    )[0]

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET level = 10, money = %s, position_x = %s, "
            "position_y = %s, position_z = %s WHERE name = %s",
            RESPEC_COST,
            spawn["x"] + 1.5,
            spawn["y"],
            spawn["z"],
            name,
        )

    return prepare


async def observed_trainer(player: PlayerAPI) -> dict:
    async with asyncio.timeout(10):
        while True:
            trainer = next(
                (
                    unit
                    for unit in player.snapshot()["nearby"]
                    if unit.get("name") == "Lyria Du Lac" and unit.get("is_trainer")
                ),
                None,
            )
            if trainer is not None:
                return trainer
            await asyncio.sleep(0.05)


def test_warrior_respecs_talents_at_class_trainer(world, eventually, saveall, at_warrior_trainer):
    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=at_warrior_trainer)
        player = PlayerAPI(client)
        assert (await talent_points(player, 1))["available_points"] == 1
        assert (await player.learn_talent(IMPROVED_HEROIC_STRIKE))["result"] == "learned"

        trainer = await observed_trainer(player)
        trainer_guid = int(trainer["guid"], 16)
        dialog = await player.talk_to(trainer_guid)
        assert dialog["result"] == "opened" and dialog["kind"] == "gossip", dialog
        unlearn = next(
            option for option in dialog["options"] if "unlearn" in option["message"].lower()
        )
        submenu = await player.choose_dialog_option(trainer_guid, unlearn["id"])
        assert submenu["result"] == "opened" and submenu["kind"] == "gossip", submenu
        confirm = next(
            option for option in submenu["options"] if "yes" in option["message"].lower()
        )
        prompt = await player.choose_dialog_option(trainer_guid, confirm["id"])
        assert prompt == {
            "result": "opened",
            "kind": "talent_wipe_confirm",
            "guid": trainer_guid,
            "cost": RESPEC_COST,
        }, prompt

        reset = await player.confirm_talent_respec(trainer_guid)
        assert reset == {
            "result": "reset",
            "trainer": trainer["guid"],
            "cost": RESPEC_COST,
            "spells": [IMPROVED_HEROIC_STRIKE_SPELL],
            "available_points": 1,
            "spent_points": 0,
        }, reset
        assert player.snapshot()["talent_points"] == {
            "available_points": 1,
            "spent_points": 0,
            "total_points": 1,
        }
        assert all(spell["id"] != IMPROVED_HEROIC_STRIKE_SPELL for spell in player.spellbook())

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT money FROM characters WHERE guid = %s",
            client.guid,
            check=lambda rows: rows == [{"money": 0}],
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell FROM character_spell WHERE guid = %s AND spell = %s",
            client.guid,
            IMPROVED_HEROIC_STRIKE_SPELL,
            check=lambda rows: rows == [],
            before=saveall,
        )
        assert player.events(("talent_reset",))[-1]["cost"] == RESPEC_COST
        assert not player.events(("unparsed", "client_error"))

    world(scenario)
