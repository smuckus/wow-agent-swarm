"""Verify live observations and policy callbacks using two disposable players."""

import asyncio
import math
import time

import pytest

from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime import Reaction, ReactionScheduler, Skill, SkillContext, SkillResult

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


def test_scheduler_defends_and_resumes_travel_while_planner_is_pending(
    world,
    settings,
    query,
    eventually,
    saveall,
    *,
    scored=False,
    select_target=None,
    pending_call=None,
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    start = navigator.nearest(0, (-9079.0, -201.0, 72.0), search=(8.0, 10.0, 8.0))
    crate = None
    if scored:
        [crate] = query(
            "mangos",
            "SELECT map, position_x AS x, position_y AS y, position_z AS z "
            "FROM gameobject WHERE guid = 30667 AND id = 161557",
        )
    endpoint = (-9059.38, -277.53, 73.47) if crate is None else tuple(crate[k] for k in "xyz")
    destination = navigator.nearest(0, endpoint)
    assert start is not None and destination is not None
    goal = dict(zip(("x", "y", "z"), destination, strict=True))

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        resources = "" if scored else "health = 65535, power1 = 65535, "
        query(
            "characters",
            f"UPDATE characters SET level = 8, {resources}map = 0, "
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
        nonlocal destination, goal
        client = await new_client(class_="mage", before_login=prepare)
        player = PlayerAPI(client)
        initial = player.snapshot()["character"]
        assert initial is not None
        observed_guid = initial["guid"]
        own_guid_text = (
            observed_guid if isinstance(observed_guid, str) else f"0x{observed_guid:016X}"
        )
        own_guid = int(own_guid_text, 16)
        initial_position = initial["position"]
        peer = None
        if scored:

            def visible_crate():
                candidates = [
                    row
                    for row in player.snapshot(radius=130)["nearby"]
                    if row.get("name") == "Milly's Harvest"
                ]
                return min(candidates, key=lambda row: row["distance"], default=None)

            assert await client.wait_until(visible_crate)
            assert int(visible_crate()["guid"], 16) & 0xFFFFFF == 30667
            if select_target is not None:
                snapshot = player.snapshot(radius=130)
                requested = await select_target(client, snapshot)
                target = visible_crate()
                assert requested.casefold() in {
                    target["name"].casefold(),
                    target["guid"].casefold(),
                }
                pos = target["position"]
                destination = await navigator.anearest(0, tuple(pos[axis] for axis in "xyz"))
                assert destination is not None
                goal = dict(zip("xyz", destination, strict=True))
            peer = await new_client(class_="mage", before_login=prepare)
        fireball = 133  # Rank 1 is supplied to the starting mage by the server.

        def nearby_thug():
            return min(
                (
                    unit
                    for unit in player.snapshot(radius=100)["nearby"]
                    if unit.get("entry") == 38 and unit["health"] > 50 and unit["distance"] > 15
                ),
                key=lambda unit: unit["distance"],
                default=None,
            )

        # A previous run can leave the closest thug awaiting its normal respawn.
        for _ in range(3):
            assert await client.wait_until(nearby_thug)
            target = nearby_thug()
            assert target is not None
            if target["distance"] < 31:
                break
            position = target["position"]
            approach = await player.move_to(
                position["x"],
                position["y"],
                position["z"],
                max_yards=target["distance"] - 23,
            )
            assert approach["result"] in {"arrived", "partial"}, approach
        else:
            pytest.fail("could not approach a live thug within fireball range")
        target_guid = int(target["guid"], 16)

        planner_started = asyncio.Event()
        planner_reply = asyncio.Event()
        travel_starts = []
        peer_cursor = None
        pulling = True

        async def planner_call():
            planner_started.set()
            if pending_call is not None:
                await pending_call(client, player.snapshot())
            await planner_reply.wait()

        async def travel(context: SkillContext) -> SkillResult:
            nonlocal pulling, peer_cursor
            assert not planner.done()
            if travel_starts and peer is not None:
                peer_cursor = peer.journal.sequence
            if pulling:
                assert (await context.action("face", target_guid))["result"] == "sent"
                result = await context.action("cast", fireball, target_guid)
                assert result["result"] == "launched", result
                pulling = False
            travel_starts.append(context.snapshot()["character"]["position"])
            result = await context.action("move_to", *destination)
            if result["result"] == "arrived":
                return SkillResult("done")
            return SkillResult("needs_replan", result["result"])

        def attacker(snapshot, event):
            assert event is not None
            guid = int(event.data["attacker"], 16)
            return next(
                (unit for unit in snapshot["nearby"] if int(unit["guid"], 16) == guid),
                None,
            )

        def attacked(event, _snapshot):
            return (
                not pulling
                and event.data.get("target") == own_guid_text
                and (scored or event.data.get("attacker") == target["guid"])
            )

        def can_defend(snapshot, event):
            unit = attacker(snapshot, event)
            return unit is not None and unit["alive"]

        async def defend(context: SkillContext) -> SkillResult:
            assert not planner.done()
            assert context.cause is not None
            if scored:
                assert -0.01 <= time.time() - context.cause.t <= 2
            guid = int(context.cause.data["attacker"], 16)
            stopped = context.snapshot()["character"]["position"]
            assert distance(travel_starts[0], stopped) > 1.0
            assert distance(goal, stopped) > 10.0
            assert (await context.action("face", guid))["result"] == "sent"
            assert (await context.action("target", guid))["result"] == "sent"
            if (result := await context.action("attack", guid))["result"] != "started":
                return SkillResult("needs_replan", result.get("reason", result["result"]))
            try:
                while True:
                    snapshot = context.snapshot(radius=75)
                    unit = attacker(snapshot, context.cause)
                    if not snapshot["character"]["alive"] or unit is None:
                        return SkillResult("needs_replan", "combat_state_lost")
                    if unit["health"] == 0:
                        break
                    await context.action("face", guid)
                    cast = await context.action("cast", fireball, guid)
                    if cast["result"] != "launched":
                        await asyncio.sleep(0.25)
            finally:
                await context.action("stop_attack")
            assert not planner.done()
            return SkillResult("done")

        scheduler = ReactionScheduler(
            player,
            {
                "move_to": player.move_to,
                "cast": player.cast,
                "face": player.face,
                "target": player.target,
                "attack": player.attack,
                "stop_attack": player.stop_attack,
            },
            (
                Reaction(
                    "attacked",
                    ("melee",),
                    attacked,
                    Skill("defend", defend, precondition=can_defend, timeout=50),
                    priority=10,
                ),
            ),
        )
        planner = asyncio.create_task(planner_call())
        try:
            await planner_started.wait()
            async with asyncio.timeout(90):
                result = await scheduler.run(
                    Skill("travel", travel, interruptible=True, restart_on_interrupt=True)
                )
            assert result.status == "done", (result, scheduler.trace)
            assert not planner.done()
            if pending_call is not None:
                planner_reply.set()
                await asyncio.wait_for(planner, timeout=35)
        finally:
            planner.cancel()
            await asyncio.gather(planner, return_exceptions=True)

        starts = len(travel_starts)
        assert starts >= 2 if scored else starts == 2, (
            scheduler.trace,
            player.events(("melee", "spell_damage")),
        )
        traces = scheduler.trace
        selected = next(record for record in traces if record["kind"] == "reaction_selected")
        interrupted = next(record for record in traces if record["kind"] == "skill_interrupted")
        defended = next(
            record
            for record in traces
            if record["kind"] == "skill_completed" and record["skill"] == "defend"
        )
        resumed = next(record for record in traces if record["kind"] == "skill_resumed")
        assert selected["sequence"] < interrupted["sequence"] < defended["sequence"]
        assert defended["sequence"] < resumed["sequence"]
        assert selected["cause_sequence"] == interrupted["trigger_sequence"]
        assert selected["invocation"] == interrupted["by"] == defended["invocation"]
        assert interrupted["invocation"] == resumed["invocation"]
        assert resumed["attempt"] == 2
        assert any(event["sequence"] == selected["cause_sequence"] for event in player.events())
        cancelled_moves = player.events(("move_cancelled",))
        assert len(cancelled_moves) == starts - 1
        for cancelled_move, restart in zip(cancelled_moves, travel_starts[1:], strict=True):
            assert distance(cancelled_move["position"], restart) < 2.0
        if scored:
            continuations = [record for record in traces if record["kind"] == "skill_resumed"]
            assert len(continuations) == starts - 1
            completed_defenses = [
                record
                for record in traces
                if record["kind"] == "skill_completed" and record["skill"] == "defend"
            ]
            assert len(completed_defenses) == len(continuations)
            for attempt, (defense, continuation) in enumerate(
                zip(completed_defenses, continuations, strict=True), start=2
            ):
                assert continuation["attempt"] == attempt
                assert continuation["invocation"] == interrupted["invocation"]
                assert defense["sequence"] < continuation["sequence"]
        if peer is not None:
            assert peer_cursor is not None
            peer_player = PlayerAPI(peer)

            def saw_resume():
                return any(
                    event.get("guid") == own_guid_text
                    and event.get("position")
                    and distance(event["position"], travel_starts[-1]) > 2
                    for event in peer_player.events(("entity_moved",), after=peer_cursor)
                )

            assert await peer.wait_until(saw_resume), "peer did not observe resumed movement"
        final = player.snapshot()["character"]["position"]
        assert distance(final, goal) < 2.0
        assert distance(final, goal) < distance(travel_starts[1], goal)
        assert distance(initial_position, final) > 50.0
        assert player.snapshot()["character"]["alive"]

        saved = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, health, position_x AS x, position_y AS y, position_z AS z "
            "FROM characters WHERE guid = %s",
            own_guid,
            check=lambda rows: (
                len(rows) == 1 and rows[0]["health"] > 0 and distance(rows[0], goal) < 2.0
            ),
            before=saveall,
        )
        assert distance(saved[0], goal) < 2.0
        if crate is not None:
            assert saved[0]["map"] == crate["map"]
            assert distance(saved[0], crate) <= 5 and abs(saved[0]["z"] - crate["z"]) <= 3
        assert not player.events(("unparsed", "client_error"))
        return {"arrival": saved[0], "interruptions": starts - 1, "peer_resume": peer is not None}

    result = world(scenario, timeout=120.0)
    if pending_call is not None:
        return result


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
