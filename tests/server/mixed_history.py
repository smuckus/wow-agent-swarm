"""Live town tasks for a disposable character prior to the field series."""

import json
import math
import time

from rotation_series import resources
from test_m2_quests import scout_turn_in

from wowswarm.evaluation.skill_review import town_scripts

START = (-8901.59, -112.716, 82.0314)


async def errands(client, player, tree, directory, path, field):
    scripts = town_scripts((directory / "town.py.txt").read_text())
    records = []

    def position():
        p = client.position
        return p.x, p.y, p.z

    def begin(skill, target):
        row = dict(skill=skill, target=target, start=resources(client, player, tree), actions=[])
        then = time.monotonic()
        records.append(row)

        def choose(options, distance=0):
            state = dict(ready=set(options) | {"done"}, distance=distance)
            cmd = scripts[skill].decide(state)
            row["actions"].append(
                dict(command=cmd, ready=sorted(state["ready"]), distance=round(distance, 1))
            )
            return cmd

        def end(outcome):
            row.update(
                seconds=round(time.monotonic() - then, 2),
                end=resources(client, player, tree),
                result=outcome,
            )
            path.write_text(json.dumps(records, indent=2))

        return choose, end

    async def walk(name, point=None, marker=False):
        choose, end = begin("navigate", name)
        if marker:
            await scout_turn_in(player, name)
        npc = None
        if point is None:

            def find():
                return next(
                    (u for u in player.snapshot(radius=100)["nearby"] if u.get("name") == name),
                    None,
                )

            assert await client.wait_until(find, 8), name
            npc = find()
            point = tuple(npc["position"][k] for k in ("x", "y", "z"))
        for _ in range(30):
            distance = math.dist(position(), point)
            cmd = choose(["move", "step"], distance)
            if cmd == "done":
                assert distance <= 4, (distance, name)
                end("arrived")
                return int(npc["guid"], 16) if npc else None
            result = await player.move_to(*point, max_yards=20 if cmd == "step" else None)
            records[-1]["actions"][-1]["result"] = result["result"]
            assert result["result"] in {"arrived", "partial"}, result
            if result["result"] == "arrived" and math.dist(position(), point) <= 4:
                end("arrived")
                return int(npc["guid"], 16) if npc else None
        raise AssertionError(("travel stalled", name, position()))

    merchant = await walk("Brother Danil")
    choose, end = begin("browse", "Brother Danil")
    assert choose(["list_stock"]) == "list_stock"
    stock = await player.list_vendor_stock(merchant)
    assert stock["result"] == "opened" and stock["items"], stock
    end(f"opened, {len(stock['items'])} offers")

    giver = await walk("Deputy Willem")
    origin = position()
    choose, end = begin("quest", "A Threat Within")
    assert choose(["talk"]) == "talk"
    assert (await player.talk_to(giver))["result"] == "opened"
    q = next(
        q["quest_id"]
        for q in player.snapshot()["quests"].values()
        if q["title"] == "A Threat Within"
    )
    assert choose(["details", "talk"]) == "details"
    assert (await player.quest_details(giver, q))["title"] == "A Threat Within"
    assert choose(["accept", "details"]) == "accept"
    assert (await player.accept_quest(giver, q))["result"] == "accepted"
    assert q in player.snapshot()["quest_log"]
    end("accepted")
    receiver = await walk("Marshal McBride", marker=True)
    choose, end = begin("quest", "A Threat Within")
    assert choose(["talk", "complete"]) == "complete"
    assert (await player.complete_quest(receiver, q))["kind"] == "offer_reward"
    assert choose(["claim", "complete"]) == "claim"
    reward = await player.choose_reward(receiver, q, 0)
    assert reward["result"] == "rewarded", reward
    end("rewarded")
    await walk("Abbey entrance", origin)
    await walk("Open ground", field)
