"""Item repair through normal game mechanics, checked in the character database."""

import asyncio

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F
from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


def test_repair_item_restores_durability_and_pays_the_server_cost(
    settings, world, query, eventually, saveall, tmp_path
):
    repairer = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND (t.npc_flags & 16384) <> 0 "
        "ORDER BY POW(c.position_x + 8949, 2) + POW(c.position_y + 132, 2) LIMIT 1",
    )[0]

    async def scenario(new_client):
        first = await new_client(class_="warrior")
        assert await first.wait_until(
            lambda: any(item.get("max_durability", 0) > 0 for item in first.inventory),
            15,
        )
        character_name = first.character.name
        await first.close()
        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT guid, online FROM characters WHERE name = %s",
            character_name,
            check=lambda rows: len(rows) == 1 and rows[0]["online"] == 0,
            timeout=15,
        )
        character_guid = rows[0]["guid"]
        weapon = query(
            "characters",
            "SELECT ii.guid, ii.durability, it.max_durability "
            "FROM character_inventory ci "
            "JOIN item_instance ii ON ii.guid = ci.item_guid "
            "JOIN mangos.item_template it ON it.entry = ii.item_id "
            "WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot = 15",
            character_guid,
        )[0]
        assert weapon["max_durability"] > 0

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
            "UPDATE characters SET money = 100, position_x = %s, position_y = %s, "
            "position_z = %s WHERE guid = %s",
            repairer["x"] + 1.5,
            repairer["y"],
            repairer["z"],
            character_guid,
        )

        client = HeadlessClient(
            settings,
            first.account,
            first.password,
            journal_path=tmp_path / "repair.jsonl",
        )
        await client.connect()
        try:
            await client.enter_world(character_name, class_="warrior")
            assert await client.wait_until(
                lambda: any(unit.get("can_repair") for unit in client.nearby(40)), 15
            )
            assert await client.wait_until(
                lambda: any(item.get("broken") is True for item in client.inventory),
                10,
            )
            broken = next(item for item in client.inventory if item.get("broken") is True)
            result = await PlayerAPI(client).repair_item(int(broken["guid"], 16))
            assert result["result"] == "repaired", result
            assert result["durability"] == weapon["max_durability"]
            assert result["broken"] is False
            assert 0 < result["money_spent"] <= 100
            assert client.me.fields.get(int(F.PLAYER_FIELD_COINAGE), 0) == (
                100 - result["money_spent"]
            )
            assert client.journal.query(["items_repaired"])[-1]["repaired_count"] == 1

            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT durability FROM item_instance WHERE guid = %s",
                weapon["guid"],
                check=lambda rows: (
                    len(rows) == 1 and rows[0]["durability"] == weapon["max_durability"]
                ),
                before=saveall,
            )
            assert query(
                "characters",
                "SELECT money FROM characters WHERE guid = %s",
                character_guid,
            ) == [{"money": 100 - result["money_spent"]}]
            assert not client.journal.query(["unparsed", "client_error"])
        finally:
            await client.close()

    world(scenario)
