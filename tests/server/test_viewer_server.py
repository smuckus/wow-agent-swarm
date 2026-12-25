"""The viewer bridge's private channel transport against the real server."""

import asyncio
import secrets
from dataclasses import replace

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F
from wowswarm.viewer import ViewerBridge, ViewerSettings

pytestmark = pytest.mark.server


def test_private_channel_carries_viewer_control_messages_between_sessions(world):
    async def scenario(new_client):
        bridge = await new_client()
        viewer = await new_client()
        outsider = await new_client()
        channel = "WowSwarm" + secrets.token_hex(4).upper()
        message = f"WSV1:VIEW:1:{viewer.character.name}"
        ack = "WSV1:ACK:1:OK"

        await bridge.join_channel(channel)
        await viewer.join_channel(channel)
        await bridge.send_channel_message(channel, message)

        def received(client, text):
            return any(
                event.get("chat_type") == "channel"
                and event.get("channel", "").lower() == channel.lower()
                and event.get("message") == text
                for event in client.journal.query(["chat"])
            )

        assert await viewer.wait_until(lambda: received(viewer, message), 10), {
            "bridge": [
                e
                for e in bridge.journal.events
                if e["kind"] in ("channel_joined", "chat", "unparsed", "client_error")
            ],
            "viewer": [
                e
                for e in viewer.journal.events
                if e["kind"] in ("channel_joined", "chat", "unparsed", "client_error")
            ],
        }
        await asyncio.sleep(0.2)
        assert not received(outsider, message)

        await viewer.send_channel_message(channel, ack)
        assert await bridge.wait_until(lambda: received(bridge, ack), 10)

        for client in (bridge, viewer, outsider):
            assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)


def test_invisible_gm_can_switch_camera_targets_and_detach(settings, temp_account, gm):
    async def scenario():
        observer_account = temp_account()
        agent_account = temp_account()
        gm.execute(f"account set gmlevel {observer_account} 2")
        server = replace(settings, dashboard_url=None, navigation_url=None)
        observer = HeadlessClient(server, observer_account, "testpass")
        agent = HeadlessClient(server, agent_account, "testpass")
        next_agent = HeadlessClient(server, temp_account(), "testpass")

        async def set_view(guid, farsight):
            assert (await observer.target(guid))["result"] == "sent"
            await asyncio.sleep(0.25)
            await observer.say(".gm setview")
            assert await observer.wait_until(
                lambda: observer.me.fields.get(F.PLAYER_FARSIGHT) == farsight, 5
            )

        try:
            await observer.connect()
            await observer.enter_world(_random_name())
            await agent.connect()
            await agent.enter_world(_random_name())

            await observer.say(".gm visible off")
            await observer.sync()
            assert await observer.wait_until(
                lambda: bool(observer.me and observer.me.fields.get(F.PLAYER_FLAGS, 0) & 0x8),
                10,
            )
            assert await agent.wait_until(lambda: observer.guid not in agent.objects.objects, 5)

            await observer.say(f".goname {agent.character.name}")
            await asyncio.sleep(1.0)
            assert await observer.wait_until(
                lambda: (
                    (obj := observer.objects.get(agent.guid)) is not None
                    and obj.name == agent.character.name
                ),
                10,
            )
            await set_view(agent.guid, agent.guid)
            await set_view(observer.guid, 0)

            await next_agent.connect()
            await next_agent.enter_world(_random_name())
            await observer.say(f".goname {next_agent.character.name}")
            await asyncio.sleep(1.0)
            assert await observer.wait_until(lambda: observer.objects.get(next_agent.guid), 5)
            await set_view(next_agent.guid, next_agent.guid)
            await set_view(observer.guid, 0)
            assert observer.guid not in agent.objects.objects
            assert not observer.journal.query(["unparsed", "client_error"])
            assert not agent.journal.query(["unparsed", "client_error"])
        finally:
            await observer.close()
            await agent.close()
            await next_agent.close()

    asyncio.run(scenario())


def test_bridge_session_and_simulated_viewer_complete_the_full_attach(
    settings, temp_account, gm, tmp_path
):
    async def scenario():
        bridge_account = temp_account()
        viewer_account = temp_account()
        agent_account = temp_account()
        for account in (bridge_account, viewer_account):
            gm.execute(f"account set gmlevel {account} 2")

        server = replace(settings, dashboard_url=None, navigation_url=None)
        viewer_name = _random_name()
        agent_name = _random_name()
        bridge_name = _random_name()
        viewer = HeadlessClient(server, viewer_account, "testpass")
        agent = HeadlessClient(server, agent_account, "testpass")
        stop = asyncio.Event()
        tasks = []
        try:
            await viewer.connect()
            await viewer.enter_world(viewer_name)
            await viewer.sync()
            await viewer.say(".gm visible off")
            assert await viewer.wait_until(
                lambda: bool(viewer.me and viewer.me.fields.get(F.PLAYER_FLAGS, 0) & 0x8), 10
            )
            await agent.connect()
            await agent.enter_world(agent_name)

            channel = "WowSwarm" + secrets.token_hex(4).upper()
            await viewer.join_channel(channel)
            bridge_settings = ViewerSettings(
                bridge_account=bridge_account,
                bridge_password="testpass",
                bridge_character=bridge_name,
                channel=channel,
                dashboard_url="http://127.0.0.1:1",
                bind="127.0.0.1",
                port=0,
            )
            bridge = ViewerBridge(bridge_settings, server_settings=server)
            bridge_clients = []
            base_factory = bridge._client_factory

            def recording_factory():
                client = base_factory()
                bridge_clients.append(client)
                return client

            bridge._client_factory = recording_factory
            roster = [
                {
                    "name": agent.character.name,
                    "guid": str(agent.guid),
                    "map": agent.map_id,
                    "stale": False,
                }
            ]
            bridge.observe_roster(roster)
            seen = 0

            async def reset_camera():
                assert (await viewer.target(viewer.guid))["result"] == "sent"
                await asyncio.sleep(0.25)
                await viewer.say(".gm setview")
                assert await viewer.wait_until(
                    lambda: viewer.me.fields.get(F.PLAYER_FARSIGHT) == 0, 5
                )

            async def respond_to_bridge():
                nonlocal seen
                while not stop.is_set():
                    events = viewer.journal.query(["chat"])
                    for event in events[seen:]:
                        seen += 1
                        message = event.get("message")
                        if (
                            event.get("chat_type") != "channel"
                            or str(event.get("channel", "")).lower() != channel.lower()
                            or not isinstance(message, str)
                        ):
                            continue
                        if message == "WSV1:PING":
                            await viewer.send_channel_message(channel, "WSV1:PONG")
                        elif message.startswith("WSV1:VIEW:"):
                            _, _, sequence, name = message.split(":", 3)
                            await viewer.say(f".goname {name}")
                            await asyncio.sleep(1.0)
                            assert await viewer.wait_until(
                                lambda: agent.guid in viewer.objects.objects, 5
                            )
                            assert (await viewer.target(agent.guid))["result"] == "sent"
                            await asyncio.sleep(0.25)
                            await viewer.say(".gm setview")
                            assert await viewer.wait_until(
                                lambda: viewer.me.fields.get(F.PLAYER_FARSIGHT) == agent.guid,
                                5,
                            )
                            await viewer.send_channel_message(channel, f"WSV1:ACK:{sequence}:OK")
                        elif message.startswith("WSV1:OFFLINE:"):
                            _, _, sequence, _ = message.split(":", 3)
                            await reset_camera()
                            await viewer.send_channel_message(
                                channel, f"WSV1:ACK:{sequence}:OFFLINE"
                            )
                    await asyncio.sleep(0.05)

            tasks = [
                asyncio.create_task(respond_to_bridge()),
                asyncio.create_task(bridge._session_loop(stop)),
            ]
            assert await _wait_for(lambda: bridge.status()["viewer_connected"], timeout=20)
            await viewer.send_channel_message(channel, "WSV1:LIST:1:1")
            expected_roster = f"WSV1:ROSTER:1:1:1:{agent.character.name}"
            assert await viewer.wait_until(
                lambda: any(
                    event.get("message") == expected_roster
                    for event in viewer.journal.query(["chat"])
                ),
                5,
            )
            await viewer.send_channel_message(channel, "WSV1:WATCH:Nobody")
            assert await viewer.wait_until(
                lambda: any(
                    event.get("message") == "WSV1:WATCH_ERROR"
                    for event in viewer.journal.query(["chat"])
                ),
                5,
            )
            await viewer.send_channel_message(channel, f"WSV1:WATCH:{agent.character.name}")
            assert await _wait_for(lambda: bridge.status()["status"] == "attached", timeout=20)
            assert viewer.me.fields.get(F.PLAYER_FARSIGHT) == agent.guid
            assert await agent.wait_until(lambda: viewer.guid not in agent.objects.objects, 5)
            visible_players = {
                obj.name for obj in agent.objects.objects.values() if obj.kind == "player"
            }
            assert viewer_name not in visible_players
            assert bridge_name not in visible_players
            assert bridge.status()["agent"] == agent.character.name

            bridge.observe_roster([])
            assert bridge.status()["status"] == "agent_offline"
            assert await _wait_for(lambda: viewer.me.fields.get(F.PLAYER_FARSIGHT) == 0, timeout=5)
            bridge.observe_roster(roster)
            assert await _wait_for(lambda: bridge.status()["status"] == "attached", timeout=10)
            assert viewer.me.fields.get(F.PLAYER_FARSIGHT) == agent.guid

            await reset_camera()
            await viewer.send_channel_message(channel, "WSV1:DETACH")
            assert await _wait_for(lambda: bridge.status()["status"] == "idle")
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await viewer.close()
            await agent.close()

    asyncio.run(scenario())


async def _wait_for(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.05)
    return True


def _random_name() -> str:
    # Avoid syllable combinations that generate reserved titles like "god" or "sir".
    syllables = ["ka", "lo", "mi", "ra", "te", "vu", "zo", "ne", "da", "fe"]
    return "".join(secrets.choice(syllables) for _ in range(4)).capitalize()
