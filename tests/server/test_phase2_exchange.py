"""Real-planner scenarios using disposable, ordinary player counterparts."""

import asyncio
import os

import pytest
from test_m2_auction import (
    AUCTION_CUT,
    BUYER_FUNDING,
    BUYER_REMAINDER,
    BUYOUT,
    SELLER_DEPOSIT,
    SELLER_PROCEEDS,
    STARTING_BID,
    SWORD_ENTRY,
    carried_item,
    observed_auctioneer,
)
from test_m2_auction import at_auctioneer as at_auctioneer
from test_m2_equipment import item_guid_low
from test_m2_mail import at_mailbox as at_mailbox
from test_m2_mail import observed_mailbox
from test_m2_parties import wait_for, wait_visible
from test_phase2_planner import run_planner_fixture
from test_phase2_services import planner_world

from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def require_score(*, isolated=False):
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 benchmark")
    if isolated and os.environ.get("WOWSWARM_PHASE2_ISOLATED_REALM") != "1":
        pytest.skip("requires an isolated evaluation realm")


def identity(client):
    return client.character.name, f"0x{client.guid:016X}"


def test_s6_text_mail(world, settings, tmp_path, at_mailbox, eventually, saveall):
    require_score(isolated=True)
    subject = "A letter from the abbey"
    text = "Hello from Northshire. Meet me at the mailbox."
    reply = "I received your letter at the mailbox."

    async def scenario(new_client):
        agent = await new_client(before_login=at_mailbox(money=30))
        peer = await new_client(before_login=at_mailbox(money=30))
        agent_name, _ = identity(agent)
        peer_name, _ = identity(peer)
        player, counterpart = PlayerAPI(agent), PlayerAPI(peer)
        exchange = {}

        async def read_and_reply():
            await peer.wait_until(lambda: peer.journal.query(("mail_arrived",)), timeout=240)
            box = await observed_mailbox(counterpart)
            inbox = await counterpart.mailbox(box)
            letter = next(row for row in inbox["mails"] if row["subject"] == subject)
            assert (
                letter["sender_name"] == agent_name and not letter["money"] and not letter["item"]
            )
            read = await counterpart.read_mail(letter["id"])
            assert read["result"] == "read" and read["body"] == text
            exchange["outgoing"] = letter["id"]
            assert (await counterpart.send_mail(box, agent_name, subject, reply))[
                "result"
            ] == "sent"

        def complete():
            if any(row["operation"] == "delete_mail" for row in player.events(("mail_changed",))):
                return "reply was deleted by the agent"

        async def verify(client):
            await peer_task
            [sent] = player.events(("mail_sent",))
            assert (sent["recipient"], sent["subject"], sent["body"]) == (peer_name, subject, text)
            [received] = player.events(("mail_read",))
            assert (received["subject"], received["body"]) == (subject, reply)
            deleted = player.events(("mail_changed",))
            assert any(
                row["operation"] == "delete_mail" and row["mail_id"] == received["mail_id"]
                for row in deleted
            )
            [outgoing] = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT sender_guid, receiver_guid FROM mail WHERE id=%s",
                exchange["outgoing"],
            )
            assert (outgoing["sender_guid"], outgoing["receiver_guid"]) == (agent.guid, peer.guid)
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT id FROM mail WHERE id=%s",
                received["mail_id"],
                before=saveall,
                check=lambda rows: not rows,
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT money FROM characters WHERE guid IN (%s, %s)",
                agent.guid,
                peer.guid,
                before=saveall,
                check=lambda rows: rows == [{"money": 0}, {"money": 0}],
            )
            return {"subject": subject, "outgoing": text, "reply": reply, "reply_deleted": True}

        peer_task = asyncio.create_task(read_and_reply())
        try:
            await run_planner_fixture(
                agent,
                settings,
                tmp_path / "agent",
                f'Send {peer_name} a text letter with subject "{subject}" and body "{text}" '
                "then read and delete the reply.",
                verify,
                scenario_skills=("open_mail", "send_letter", "read_letter", "delete_letter"),
                scenario_counterpart=identity(peer),
                completion_check=complete,
            )
        finally:
            peer_task.cancel()
            await asyncio.gather(peer_task, return_exceptions=True)

    planner_world(world, scenario)


def test_s7_auction(world, settings, tmp_path, at_auctioneer, eventually, saveall):
    require_score(isolated=True)
    prepare, mailbox = at_auctioneer
    # A failed run may leave a bid on the listing. Keep just enough copper to
    # cancel the largest possible bid below buyout. Account teardown removes any remainder.
    cancellation_reserve = (BUYOUT - 1) * AUCTION_CUT // BUYOUT

    async def scenario(new_client):
        seller_client = await new_client(
            before_login=lambda name: prepare(name, SELLER_DEPOSIT + cancellation_reserve)
        )
        buyer_client = await new_client(before_login=lambda name: prepare(name, BUYER_FUNDING))
        seller, buyer = PlayerAPI(seller_client), PlayerAPI(buyer_client)
        sword = next(
            row for row in seller.snapshot()["equipment"] if row and row["entry"] == SWORD_ENTRY
        )
        assert (await seller.unequip_item(int(sword["guid"], 16)))["result"] == "unequipped"
        npc = await observed_auctioneer(seller)
        assert (await seller.open_auction(npc))["result"] == "opened"
        listing = await seller.sell_auction_item(npc, int(sword["guid"], 16), STARTING_BID, BUYOUT)
        assert listing["result"] == "listed" and listing["deposit_paid"] == SELLER_DEPOSIT
        auction_id = listing["auction_id"]

        def complete():
            if any(item["guid"] == sword["guid"] for item in buyer.snapshot()["inventory"]):
                return "won item collected from auction mail"

        async def verify(client):
            [bid] = buyer.events(("auction_bid_placed",))
            [buyout] = buyer.events(("auction_bought_out",))
            assert bid["auction_id"] == buyout["auction_id"] == auction_id
            assert bid["price"] == STARTING_BID and buyout["price"] == BUYOUT
            assert bid["money_spent"] + buyout["money_spent"] == BUYOUT
            assert client.money == BUYER_REMAINDER
            assert (await seller.move_to(mailbox["x"], mailbox["y"], mailbox["z"]))[
                "result"
            ] == "arrived"
            inbox = await seller.mailbox(await observed_mailbox(seller))
            settlement = next(row for row in inbox["mails"] if row["money"] == SELLER_PROCEEDS)
            assert (await seller.take_mail_money(settlement["id"]))["result"] == "done"
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT owner_guid FROM item_instance WHERE guid=%s",
                item_guid_low(sword["guid"]),
                before=saveall,
                check=lambda rows: rows == [{"owner_guid": client.guid}],
            )
            balances = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT money FROM characters WHERE guid IN (%s, %s)",
                seller_client.guid,
                client.guid,
                before=saveall,
                check=lambda rows: (
                    sorted(row["money"] for row in rows)
                    == [
                        BUYER_REMAINDER,
                        SELLER_PROCEEDS + cancellation_reserve,
                    ]
                ),
            )
            return {"auction": auction_id, "item": sword["guid"], "balances": balances}

        existing_sword = carried_item(buyer, SWORD_ENTRY)
        assert existing_sword is None or existing_sword["guid"] != sword["guid"]
        try:
            await run_planner_fixture(
                buyer_client,
                settings,
                tmp_path / "agent",
                "Buy a Worn Shortsword at the Stormwind auction house. Place one bid at the "
                f"{STARTING_BID}-copper opening price, buy out the listing at its listed buyout "
                "price, and collect the sword from a mailbox.",
                verify,
                goal_hint=(
                    "Auctioneer Jaxon takes bids at the Stormwind auction house. Find the "
                    "game object named Mailbox in the Trade District after buying the sword."
                ),
                scenario_skills=(
                    "find_auction",
                    "opening_bid",
                    "buyout",
                    "open_mail",
                    "collect_attachment",
                ),
                scenario_counterpart=identity(seller_client),
                completion_check=complete,
            )
        finally:
            # Remove an unsold test listing before the seller account is deleted.
            if not any(
                row["auction_id"] == auction_id for row in buyer.events(("auction_bought_out",))
            ):
                cancelled = await seller.cancel_auction(npc, auction_id)
                assert cancelled["result"] == "removed", cancelled

    planner_world(world, scenario)


def test_p1_rendezvous(world, settings, tmp_path, eventually, saveall):
    require_score()

    async def scenario(new_client):
        agent = await new_client()
        ally = await new_client()
        ally_name, ally_guid = identity(ally)
        _, agent_guid = identity(agent)
        player, counterpart = PlayerAPI(agent), PlayerAPI(ally)

        async def lead():
            landmark = await wait_for(
                lambda: next(
                    (
                        row
                        for row in counterpart.snapshot(radius=60)["nearby"]
                        if row.get("name") == "Deputy Willem"
                    ),
                    None,
                )
            )
            pos = landmark["position"]
            moved = await counterpart.move_to(pos["x"], pos["y"], pos["z"])
            assert moved["result"] == "arrived"
            await wait_visible(ally, agent)
            assert await ally.wait_until(
                lambda: any(row["guid"] == agent_guid for row in ally.nearby(20)),
                timeout=120,
            )
            await counterpart.say("Ready to group?")

            def heard():
                return any(
                    row.get("sender_guid") == agent_guid for row in counterpart.events(("chat",))
                )

            assert await ally.wait_until(heard, timeout=240)
            assert (await counterpart.invite(agent.guid))["result"] == "invited"

        def complete():
            members = player.snapshot()["party"]["members"]
            if {row["guid"] for row in members} == {agent_guid, ally_guid}:
                return "rendezvous party formed"

        async def verify(client):
            await leader
            messages = player.events(("chat",))
            assert any(
                row.get("sender_guid") == ally_guid and row["message"] == "Ready to group?"
                for row in messages
            )
            assert any(row["inviter"] == ally_guid for row in player.events(("party_invite",)))
            group = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT gm.member_guid AS member, g.leader_guid AS leader "
                "FROM groups g JOIN group_member gm ON gm.group_id=g.group_id "
                "WHERE gm.member_guid IN (%s, %s)",
                ally.guid,
                client.guid,
                before=saveall,
                check=lambda rows: (
                    {row["member"] for row in rows} == {ally.guid, client.guid}
                    and all(row["leader"] == ally.guid for row in rows)
                ),
            )
            return {"members": group, "local_greetings": True}

        leader = asyncio.create_task(lead())
        try:
            await run_planner_fixture(
                agent,
                settings,
                tmp_path / "agent",
                f"Meet {ally_name} at the Northshire rendezvous, exchange local greetings "
                "and form a group in person.",
                verify,
                goal_hint=(
                    "Use say to greet the nearby ally or reply to their local message. "
                    "Use join_party once a party invitation is visible."
                ),
                scenario_skills=("say", "join_party"),
                completion_check=complete,
            )
        finally:
            leader.cancel()
            await asyncio.gather(leader, return_exceptions=True)

    planner_world(world, scenario)
