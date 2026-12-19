"""Verify live observations and policy callbacks using two disposable players."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


def test_party_and_chat_callbacks_deliver_live_while_script_keeps_working(
    world, eventually, saveall
):
    async def scenario(new_client):
        receiver = await new_client()
        player = PlayerAPI(receiver)
        heard_say = asyncio.Event()
        visible = asyncio.Event()
        invited = asyncio.Event()
        delivered = []
        conditions = []
        interval = 0.02
        ticks = 0

        async def local_work():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(interval)

        async def receive(event):
            delivered.append(event)
            assert player.snapshot()["state_version"] >= event.state_version
            if event.kind == "identified" and event.data.get("type") == "player":
                visible.set()
            elif event.kind == "chat" and event.data.get("message") == "Ready at the abbey":
                heard_say.set()
            elif event.kind == "party_invite":
                invited.set()

        async def receive_condition(event):
            conditions.append(event)

        work = asyncio.create_task(local_work())
        try:
            async with (
                player.on_event(receive, ("identified", "appeared", "chat", "party_invite")),
                player.on_condition(
                    "invitation_pending",
                    lambda event, snapshot: snapshot["party"]["invitation"] is not None,
                    receive_condition,
                    ("party_invite",),
                ),
                asyncio.timeout(20),
            ):
                sender = await new_client()
                sender_guid = f"0x{sender.guid:016X}"
                await visible.wait()
                assert any(
                    event.kind == "appeared" and event.data.get("guid") == sender_guid
                    for event in delivered
                )
                assert await sender.wait_until(
                    lambda: any(
                        item.get("name") == receiver.character.name for item in sender.nearby(25)
                    )
                )
                await PlayerAPI(sender).say("Ready at the abbey")
                await heard_say.wait()
                assert (await PlayerAPI(sender).invite(receiver.guid))["result"] == "invited"
                await invited.wait()
                assert await receiver.wait_until(lambda: bool(conditions))
                assert conditions[0].cause.data["inviter"] == sender_guid
                assert conditions[0].state_version >= conditions[0].cause.state_version
                assert await player.accept_invite() == {"result": "joined"}
                assert ticks > 1

            sequences = [event.sequence for event in delivered]
            assert sequences == sorted(set(sequences))
            assert any(
                event.source == "SMSG_MESSAGECHAT" and event.data.get("sender_guid") == sender_guid
                for event in delivered
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT member_guid FROM group_member WHERE member_guid IN (%s, %s)",
                receiver.guid,
                sender.guid,
                check=lambda rows: len(rows) == 2,
                before=saveall,
            )
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    world(scenario)
