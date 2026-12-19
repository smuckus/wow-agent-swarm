"""Verify live observations and policy callbacks using two disposable players."""

import asyncio
import math

import pytest

from wowswarm.client.objects import F
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


def test_party_and_chat_callbacks_deliver_live_while_script_keeps_working(
    world, eventually, saveall
):
    async def scenario(new_client):
        receiver = await new_client()
        player = PlayerAPI(receiver)
        heard_say = asyncio.Event()
        visible_players = asyncio.Queue()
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
                visible_players.put_nowait(event.data["guid"])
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
                while await visible_players.get() != sender_guid:
                    pass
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


def test_combat_callback_interrupts_travel_and_then_resumes(
    world, settings, query, eventually, saveall
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    start = navigator.nearest(0, (-9130.0, -182.0, 74.6), search=(12.0, 30.0, 12.0))
    assert start is not None

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET level = 3, health = 65535, power1 = 65535, map = 0, "
            "position_x = %s, position_y = %s, position_z = %s, orientation = 0 "
            "WHERE name = %s",
            start[0],
            start[1],
            start[2],
            name,
        )

    def distance(a, b):
        return math.hypot(a["x"] - b["x"], a["y"] - b["y"])

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=prepare)
        player = PlayerAPI(client)
        initial = player.snapshot()["character"]
        assert initial is not None
        observed_guid = initial["guid"]
        own_guid_text = (
            observed_guid if isinstance(observed_guid, str) else f"0x{observed_guid:016X}"
        )
        own_guid = int(own_guid_text, 16)
        initial_position = initial["position"]
        start_xyz = (start[0], start[1], start[2])

        def live_hostiles():
            return [
                unit
                for unit in player.snapshot(radius=120)["nearby"]
                if unit.get("faction_template") == 17 and unit.get("alive")
            ]

        assert await client.wait_until(lambda: bool(live_hostiles()))
        routes = []
        for unit in live_hostiles():
            unit_position = unit["position"]
            dx = unit_position["x"] - start_xyz[0]
            dy = unit_position["y"] - start_xyz[1]
            separation = math.hypot(dx, dy)
            if separation < 25.0:
                continue
            approach = (
                unit_position["x"] + 35.0 * dx / separation,
                unit_position["y"] + 35.0 * dy / separation,
                unit_position["z"],
            )
            destination = await navigator.anearest(0, approach, search=(10.0, 20.0, 10.0))
            if destination is None:
                continue
            path = await navigator.apath(0, start_xyz, destination)
            if not path.found or path.status != "complete":
                continue
            progress = 0.0
            closest_distance = math.inf
            closest_progress = 0.0
            previous = None
            for point in path.points:
                if previous is not None:
                    progress += math.hypot(point[0] - previous[0], point[1] - previous[1])
                to_unit = math.hypot(point[0] - unit_position["x"], point[1] - unit_position["y"])
                if to_unit < closest_distance:
                    closest_distance = to_unit
                    closest_progress = progress
                previous = point
            remaining = path.length - closest_progress
            if closest_distance <= 15.0 and closest_progress >= 20.0 and remaining >= 20.0:
                routes.append((min(closest_progress, remaining), destination))
        assert routes, "no live hostile lies safely along a complete route from the start"
        destination = max(routes, key=lambda item: item[0])[1]
        goal = {"x": destination[0], "y": destination[1], "z": destination[2]}

        travel_paused = asyncio.Event()
        combat_finished = asyncio.Event()
        travel_attempts = []
        combat = {}
        travel_task = None
        handling_attack = False

        async def travel_script():
            while True:
                travel_attempts.append(player.snapshot()["character"]["position"])
                try:
                    result = await player.move_to(*destination)
                except asyncio.CancelledError:
                    travel_paused.set()
                    await combat_finished.wait()
                    continue
                if result["result"] == "interrupted":
                    travel_paused.set()
                    await combat_finished.wait()
                    continue
                assert result["result"] == "arrived", result
                return result

        def attacked(event, snapshot):
            return (
                event.data.get("target") == own_guid_text
                and event.data.get("attacker") != own_guid_text
            )

        async def combat_routine(event):
            nonlocal handling_attack
            if handling_attack:
                return
            handling_attack = True
            attacker_guid = int(event.cause.data["attacker"], 16)
            snapshot = player.snapshot(radius=75)
            attacker = next(
                (unit for unit in snapshot["nearby"] if int(unit["guid"], 16) == attacker_guid),
                None,
            )
            assert attacker is not None and attacker["alive"]
            assert travel_task is not None and not travel_task.done()
            combat["attacker_guid"] = attacker_guid
            combat["attacker_name"] = attacker.get("name")
            combat["interrupted_at"] = snapshot["character"]["position"]
            travel_task.cancel()
            try:
                await asyncio.wait_for(travel_paused.wait(), timeout=5)
                interrupted = player.snapshot()["character"]["position"]
                combat["stopped_at"] = interrupted
                assert distance(initial_position, interrupted) > 15.0
                assert distance(goal, interrupted) > 10.0
                await player.face(attacker_guid)
                await player.target(attacker_guid)
                result = await player.attack(attacker_guid)
                assert result["result"] == "started", result

                def attacker_dead():
                    target = client.objects.get(attacker_guid)
                    return target is None or int(target.fields.get(F.UNIT_HEALTH, 0)) == 0

                await client.wait_until(attacker_dead, timeout=30.0)
                await player.stop_attack()
                after_combat = player.snapshot()["character"]
                assert after_combat is not None and after_combat["alive"]
                combat["health_after"] = after_combat["health"]
                combat["attacker_dead"] = True
            finally:
                combat_finished.set()

        async with player.on_condition(
            "player_attacked", attacked, combat_routine, ("attack_started", "melee")
        ):
            travel_task = asyncio.create_task(travel_script())
            travel_result = await asyncio.wait_for(travel_task, timeout=90.0)

        assert travel_result["result"] == "arrived", travel_result
        assert len(travel_attempts) >= 2, travel_attempts
        assert combat["attacker_dead"] is True
        assert combat["health_after"] > 0
        assert distance(initial_position, combat["stopped_at"]) > 15.0
        assert distance(combat["stopped_at"], goal) > 10.0
        final = player.snapshot()["character"]["position"]
        assert distance(final, goal) < 2.0
        assert distance(final, goal) < distance(combat["stopped_at"], goal)
        assert distance(initial_position, final) > 50.0
        assert player.snapshot()["character"]["alive"]

        saved = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT health, position_x AS x, position_y AS y, position_z AS z "
            "FROM characters WHERE guid = %s",
            own_guid,
            check=lambda rows: (
                len(rows) == 1 and rows[0]["health"] > 0 and distance(rows[0], goal) < 2.0
            ),
            before=saveall,
        )
        assert distance(saved[0], goal) < 2.0
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=120.0)


def test_range_condition_fires_when_an_already_visible_player_walks_closer(world):
    async def scenario(new_client):
        watcher = await new_client()
        walker = await new_client()
        player = PlayerAPI(watcher)
        walker_guid = f"0x{walker.guid:016X}"
        location = player.snapshot()["character"]["position"]
        assert (await walker.move_to(-8985.33, -149.461, 82.0318))["result"] == "arrived"

        def local_player(snapshot):
            return next((unit for unit in snapshot["nearby"] if unit["guid"] == walker_guid), None)

        assert await watcher.wait_until(
            lambda: (
                (observed := local_player(player.snapshot(radius=75))) is not None
                and observed["distance"] > 30
            )
        )

        near = asyncio.Event()
        evidence = []

        async def on_near(event):
            evidence.append(event)
            near.set()

        def entered_range(event, snapshot):
            unit = local_player(snapshot)
            return (
                event.data.get("guid") == walker_guid and unit is not None and unit["distance"] < 25
            )

        async with player.on_condition(
            "player_in_say_range", entered_range, on_near, ("entity_moved",)
        ):
            walking = asyncio.create_task(
                walker.move_to(location["x"], location["y"], location["z"])
            )
            try:
                await asyncio.wait_for(near.wait(), timeout=15)
                assert not walking.done()
                assert evidence[0].cause.kind == "entity_moved"
                assert (await walking)["result"] == "arrived"
            finally:
                if not walking.done():
                    walking.cancel()
                    await asyncio.gather(walking, return_exceptions=True)

    world(scenario)
