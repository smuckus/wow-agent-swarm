"""Item repair through normal game mechanics, checked in the character database."""

import asyncio

import pytest

from wowswarm.client.objects import F
from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


@pytest.fixture
def repair_fixture(query, eventually, saveall):
    repairer = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND (t.npc_flags & 16384) <> 0 "
        "ORDER BY POW(c.position_x + 8949, 2) + POW(c.position_y + 132, 2) LIMIT 1",
    )[0]
    state = {}

    def prepare(name, funds):
        character = eventually(
            "characters",
            "SELECT guid FROM characters WHERE name = %s",
            name,
        )[0]
        character_guid = character["guid"]
        weapon = eventually(
            "characters",
            "SELECT ii.guid, ii.durability, it.max_durability "
            "FROM character_inventory ci "
            "JOIN item_instance ii ON ii.guid = ci.item_guid "
            "JOIN mangos.item_template it ON it.entry = ii.item_id "
            "WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot = 15",
            character_guid,
        )[0]
        assert weapon["max_durability"] > 0
        state.update(character_guid=character_guid, weapon=weapon)

        # R28: the allowance lives only on this disposable account. The repair
        # fee is consumed by the normal game sink; any remainder disappears with
        # the temporary account teardown.
        query(
            "characters",
            "UPDATE item_instance SET durability = 0 WHERE guid = %s",
            weapon["guid"],
        )
        query(
            "characters",
            "UPDATE characters SET money = %s, position_x = %s, position_y = %s, "
            "position_z = %s WHERE guid = %s",
            funds,
            repairer["x"] + 1.5,
            repairer["y"],
            repairer["z"],
            character_guid,
        )

    async def setup(new_client, *, after_prepare=None, funds=100):
        first = await new_client(class_="warrior")
        assert await first.wait_until(
            lambda: any(item.get("max_durability", 0) > 0 for item in first.inventory),
            15,
        )
        character_name = first.character.name
        await first.close()
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE name = %s",
            character_name,
            check=lambda rows: len(rows) == 1 and rows[0]["online"] == 0,
            timeout=15,
        )

        def install(name):
            prepare(name, funds)
            if after_prepare:
                after_prepare(name, state["character_guid"])

        client = await new_client(
            character_name,
            account=first.account,
            password=first.password,
            reconnect=True,
            watch_client=True,
            class_="warrior",
            before_login=install,
        )
        assert await client.wait_until(
            lambda: any(unit.get("can_repair") for unit in client.nearby(40)), 15
        )
        assert await client.wait_until(
            lambda: any(item.get("broken") is True for item in client.inventory),
            10,
        )
        return client

    async def verify(client, *, starting_balance=100):
        [repaired] = client.journal.query(["items_repaired"])
        assert repaired["repaired_count"] == 1
        assert 0 < repaired["money_spent"] <= 100
        assert int(repaired["item"], 16) & 0xFFFFFFFF == state["weapon"]["guid"]
        balance = starting_balance - repaired["money_spent"]

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT durability FROM item_instance WHERE guid = %s",
            state["weapon"]["guid"],
            check=lambda rows: (
                len(rows) == 1 and rows[0]["durability"] == state["weapon"]["max_durability"]
            ),
            before=saveall,
        )
        assert query(
            "characters",
            "SELECT money FROM characters WHERE guid = %s",
            state["character_guid"],
        ) == [{"money": balance}]
        assert not client.journal.query(["unparsed", "client_error"])
        return {
            "weapon_guid": state["weapon"]["guid"],
            "durability": state["weapon"]["max_durability"],
            "money_spent": repaired["money_spent"],
            "balance": balance,
        }

    return setup, verify


def test_repair_item_restores_durability_and_pays_the_server_cost(world, repair_fixture):
    setup, verify = repair_fixture

    async def scenario(new_client):
        client = await setup(new_client)
        broken = next(item for item in client.inventory if item.get("broken") is True)
        result = await PlayerAPI(client).repair_item(int(broken["guid"], 16))
        assert result["result"] == "repaired" and result["broken"] is False, result
        evidence = await verify(client)
        assert result["durability"] == evidence["durability"]
        assert result["money_spent"] == evidence["money_spent"]
        assert client.me.fields.get(int(F.PLAYER_FIELD_COINAGE), 0) == evidence["balance"]

    world(scenario)
