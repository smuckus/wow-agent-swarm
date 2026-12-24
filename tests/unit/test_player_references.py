"""Check the public reference boundary before calls reach the protocol client."""

import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.player import PlayerAPI
from wowswarm.reference.matching import AmbiguousReference


def test_quoted_ids_reach_the_client_as_integers():
    cases = [
        ("face", ("0x10",), (16,)),
        ("target", ("16",), (16,)),
        ("attack", ("16",), (16,)),
        ("loot", ("16",), (16,)),
        ("loot_item", ("0",), (0,)),
        ("spirit_heal", ("16",), (16,)),
        ("read_object", ("16",), (16,)),
        ("read_page", ("18",), (18,)),
        ("recipe", ("42",), (42,)),
        ("track", ("42",), (42,)),
        ("craft", ("42",), (42,)),
        ("gather", ("16",), (16,)),
        ("skin", ("16",), (16,)),
        ("disenchant", ("16",), (16,)),
        ("transport_status", ("16",), (16,)),
        ("board_transport", ("16",), (16,)),
        ("enter_portal", ("42",), (42,)),
        ("choose_dialog_option", ("16", "0"), (16, 0, None)),
        ("quest_details", ("16", "42"), (16, 42)),
        ("quest_info", ("42",), (42,)),
        ("quest_status", ("16",), (16,)),
        ("accept_quest", ("16", "42"), (16, 42)),
        ("complete_quest", ("16", "42"), (16, 42)),
        ("abandon_quest", ("42",), (42,)),
        ("choose_reward", ("16", "42", "1"), (16, 42, "1")),
        ("list_vendor_stock", ("16",), (16,)),
        ("buy_item", ("16", "42"), (16, 42, 1)),
        ("sell_item", ("16", "42"), (16, 42, None)),
        ("repair_items", ("16",), (16,)),
        ("repair_item", ("16", "42"), (16, 42)),
        ("buyback_item", ("16", "42"), (16, 42)),
        ("open_auction", ("16",), (16,)),
        ("list_auctions", ("16",), (16, "")),
        ("list_my_auctions", ("16",), (16, 0)),
        ("list_bid_auctions", ("16", 0, ["42", 43]), (16, 0, [42, 43])),
        ("sell_auction_item", ("16", "42", 1), (16, 42, 1, 0, 480)),
        ("bid_auction", ("16", "42", 1), (16, 42, 1)),
        ("cancel_auction", ("16", "42"), (16, 42)),
        ("flight_map", ("16",), (16,)),
        ("fly_to", ("16", "42"), (16, 42)),
        ("equip_item", ("16", "15"), (16, 15)),
        ("unequip_item", ("16",), (16,)),
        ("destroy_item", ("16",), (16, None)),
        ("use_item", ("16", "42", "0"), (16, 42, 0)),
        ("cooldown", ("42",), (42,)),
        ("list_trainer", ("16",), (16,)),
        ("train_spell", ("16", "42"), (16, 42)),
        ("bind_home", ("16",), (16,)),
        ("learn_talent", ("42", "2"), (42, 2)),
        ("confirm_talent_respec", ("16",), (16,)),
        ("mailbox", ("16",), (16,)),
        ("read_mail", ("42",), (42,)),
        ("take_mail_money", ("42",), (42,)),
        ("take_mail_item", ("42",), (42,)),
        ("delete_mail", ("42",), (42,)),
        ("return_mail", ("42",), (42,)),
        ("inspect", ("16",), (16,)),
        ("request_trade", ("16",), (16,)),
        ("offer_trade_item", ("0", "16"), (0, 16)),
        ("invite", ("16",), (16,)),
    ]

    async def scenario():
        for name, supplied, expected in cases:
            wire = {
                "enter_portal": "enter_area_trigger",
                "choose_dialog_option": "select_gossip",
            }.get(name, name)
            if name in {"recipe", "cooldown"}:

                def record(*args, **kwargs):
                    return args, kwargs
            else:

                async def record(*args, **kwargs):
                    return args, kwargs

            client = SimpleNamespace(**{wire: record}, cached_transports=lambda: [])
            call = getattr(PlayerAPI(client), name)(*supplied)
            args, _ = await call if asyncio.iscoroutine(call) else call
            assert args == expected, name
            assert all(type(arg) is int for arg in args if isinstance(arg, int)), name

    asyncio.run(scenario())


def test_observed_names_can_be_fuzzy_but_ambiguous_references_do_not_dispatch():
    units = [
        {"guid": "0x10", "name": "Training Dummy"},
        {"guid": "0x11", "name": "Flight Master"},
    ]
    items = [{"guid": "0x20", "entry": 18, "name": "Linen Cloak"}]
    dispatched = []

    async def dispatch(*args):
        dispatched.append(args)
        return {"result": "ok"}

    client = SimpleNamespace(
        nearby=lambda _: units,
        carried_inventory=items,
        quests={42: {"title": "A Delivery"}},
        dialog={"guid": 16, "options": [{"id": 0, "message": "Show me the bank"}]},
        flight={"guid": 17, "destinations": [{"node": 11, "name": "Stormwind Harbor"}]},
        talk_to=dispatch,
        equip_item=dispatch,
        accept_quest=dispatch,
        select_gossip=dispatch,
        fly_to=dispatch,
        cast=dispatch,
    )
    player = PlayerAPI(client)
    player.spellbook = lambda: [{"id": 133, "name": "Fireball", "rank": "Rank 1"}]

    async def scenario():
        await player.talk_to("Trainng Dummy")
        await player.equip_item("Linen Clok", "14")
        await player.accept_quest("Training Dummy", "A Delivry")
        await player.choose_dialog_option("0x10", "Show me the bnk")
        await player.fly_to("Flight Master", "Stormwind Harbr")
        await player.cast("Firebal", "Training Dummy")
        assert dispatched == [(16,), (32, 14), (16, 42), (16, 0, None), (17, 11), (133, 16)]

        units.append({"guid": "0x12", "name": "Training Dummy"})
        items.append({"guid": "0x21", "entry": 18, "name": "Linen Cloak"})
        client.quests[43] = {"title": "A Delivery"}
        client.flight["destinations"].append({"node": 12, "name": "Stormwind Harbors"})

        for call in (
            lambda: player.talk_to("Training Dummy"),
            lambda: player.equip_item("Linen Clok"),
            lambda: player.accept_quest("0x10", "A Delivery"),
            lambda: player.fly_to("Flight Master", "Stormwind Harbr"),
        ):
            with pytest.raises(AmbiguousReference):
                await call()
        assert len(dispatched) == 6

    asyncio.run(scenario())


def test_opaque_ids_and_multi_argument_references():
    calls = []

    async def record(*args, **kwargs):
        calls.append((args, kwargs))

    client = SimpleNamespace(
        wait_for_transport_stop=record,
        follow_road=record,
        send_mail=record,
        read_mail=record,
    )
    player = PlayerAPI(client)

    async def scenario():
        await player.wait_for_transport_stop("20808", map_id="0", after_node="12")
        await player.follow_road(segment="33")
        await player.send_mail("0x10", "Recipient", "Hello", "", item="33")
        with pytest.raises(ValueError, match="mail letter requires an ID"):
            # A descriptive subject cannot substitute for an opaque inbox letter.
            await player.read_mail("not a handle")
        assert calls[0][0] == (20808,)
        assert (calls[0][1]["map_id"], calls[0][1]["after_node"]) == (0, 12)
        assert calls[1][1]["segment"] == 33
        assert calls[2][0][0] == 16 and calls[2][1]["item"] == 33

    asyncio.run(scenario())


def test_named_loot_is_resolved_only_in_the_same_loot_window():
    client = HeadlessClient(ServerSettings(), "test", "test")
    window = {"items": [{"slot": 2, "item": 117}]}
    client.loot_window = window
    client._item_info[117] = {"name": "Tough Jerky"}
    packets = []

    async def request(_action, _opcode, payload, _accept):
        packets.append(payload)
        return SimpleNamespace(name="SMSG_LOOT_REMOVED")

    client._game_request = request
    player = PlayerAPI(client)

    async def scenario():
        assert await player.loot_item("Togh Jerky") == {"result": "stored", "slot": 2}
        client.loot_window = {"items": [{"slot": 2, "item": 117}, {"slot": 3, "item": 117}]}
        with pytest.raises(AmbiguousReference):
            await player.loot_item("Tough Jerky")
        assert (await client.loot_item(2, expected_window=window))["reason"] == (
            "loot_window_changed"
        )
        assert packets == [bytes([2])]

    asyncio.run(scenario())


def test_service_names_require_an_id_when_two_observed_npcs_share_the_name():
    from wowswarm.evaluation.profession_skills import ProfessionSkills
    from wowswarm.evaluation.quest_skills import service_options

    units = [
        {"guid": "0x10", "name": "Traveling Merchant", "is_vendor": True, "alive": True},
        {"guid": "0x11", "name": "Traveling Merchant", "is_vendor": False, "alive": True},
    ]
    ctx = SimpleNamespace(
        snapshot=lambda **_: {"nearby": units},
        inputs={"target": "Travelng Merchant"},
    )
    assert ProfessionSkills._npc(ctx, "is_vendor") == units[0]
    units[1]["is_vendor"] = True
    assert ProfessionSkills._npc(ctx, "is_vendor") is None
    assert service_options(units) == ["0x10", "0x11"]
    assert ProfessionSkills._npc(ctx, "is_vendor", "17") == units[1]
