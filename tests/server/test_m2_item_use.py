"""Item use through normal game mechanics, checked in the character database."""

import asyncio

import pytest

from wowswarm.policy import GameAPI

pytestmark = pytest.mark.server


def test_item_use_consumes_a_starting_stack_and_returns_server_failures(
    world, query, eventually, saveall
):
    async def scenario(new_client):
        # Every value here belongs to a disposable test character. The only item
        # removed is one unit of its ordinary starting food, consumed by the normal
        # item-use spell (R28).
        client = await new_client(class_="warrior")
        g = GameAPI(client)
        jerky = next(item for item in g.inventory if item["entry"] == 117)
        assert jerky["count"] == 4

        result = await g.use_item(int(jerky["guid"], 16))
        assert result["result"] in {"started", "launched"}, result
        assert result["item"] == jerky["guid"] and result["spell"] == 433
        assert await client.wait_until(
            lambda: next(item for item in g.inventory if item["entry"] == 117)["count"] == 3
        )
        assert client.journal.query(["item_changed"])[-1]["count"] == 3
        assert client.journal.query(["item_use_result"])[-1]["spell"] == 433

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT ii.count FROM character_inventory ci "
            "JOIN item_instance ii ON ii.guid = ci.item_guid "
            "WHERE ci.guid = %s AND ii.item_id = 117",
            client.guid,
            check=lambda rows: len(rows) == 1 and rows[0]["count"] == 3,
            before=saveall,
        )

        # A starting weapon has no on-use spell. The request reaches the server
        # through a real inventory position, and its concrete error is returned.
        weapon = next(item for item in g.inventory if item["entry"] == 25)
        result = await g.use_item(int(weapon["guid"], 16))
        assert result == {
            "result": "failed",
            "reason": "item_not_found",
            "item": weapon["guid"],
        }
        assert client.journal.query(["action_failed"])[-1]["action"] == "use_item"
        assert query(
            "characters",
            "SELECT ii.count FROM character_inventory ci "
            "JOIN item_instance ii ON ii.guid = ci.item_guid "
            "WHERE ci.guid = %s AND ii.item_id = 25",
            client.guid,
        ) == [{"count": 1}]
        assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)
