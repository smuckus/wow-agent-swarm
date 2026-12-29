"""Exercise public questions, private answers and independent loot verification."""

import asyncio
import os
import time

import pytest
import test_m2_quest_objectives as scenarios

from wowswarm.evaluation.local_social import missing, peers
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.player import PlayerAPI

pytestmark = [
    pytest.mark.server,
    pytest.mark.long_scenario,
    pytest.mark.skipif(not os.getenv("WOWSWARM_SOCIAL_MODEL"), reason="requires local chat model"),
]

FIELD = (-8994.59, -312.364, 71.9033)


async def collect_evidence(player, planner):
    for _ in range(6):
        state = player.snapshot(radius=None)
        target = min(
            (u for u in state["nearby"] if u.get("entry") == 38 and u.get("alive")),
            key=lambda u: u["distance"],
        )
        guid = target["guid"]
        async with asyncio.timeout(40):
            while True:
                target = next(
                    u for u in player.snapshot(radius=None)["nearby"] if u["guid"] == guid
                )
                if not target["alive"]:
                    break
                if target["distance"] > 2.5:
                    await player.move_to(*scenarios.position(target), max_yards=8)
                else:
                    await player.face(guid)
                    if player._client.attacking != int(guid, 16):
                        await player.attack(guid)
                await asyncio.sleep(0.3)
        await asyncio.sleep(0.4)
        before = player.snapshot(radius=None)
        loot = await player.loot(guid)
        assert loot["result"] == "opened", loot
        for row in loot["items"]:
            if row["item"] == 752:
                assert (await player.loot_item(row["slot"]))["result"] == "stored"
        await player.release_loot()
        await asyncio.sleep(0.4)
        receipts = player.events(("loot_opened",), after=before["event_sequence"])
        planner.adventure.observe_result(
            "loot",
            {"target": guid},
            before,
            player.snapshot(radius=None),
            "done",
            "stored",
            loot_events=receipts,
        )
        if scenarios.inventory_count(player, 752):
            assert 752 in planner.adventure.advice.verified, receipts
            return
    pytest.fail("No quest-item drop")


def test_item_advice(world, settings, db, query, eventually, saveall, tmp_path):
    async def scenario(new_client):
        records = []

        async def agent(*, spectator=False):
            def prepare(name):
                scenarios.seed_character(
                    name,
                    db=db,
                    eventually=eventually,
                    level=9,
                    map_id=0,
                    start=FIELD if spectator else (-8933.54, -136.523, 83.45),
                    rewarded=(783,),
                )

            who = dict(race="human", class_="warrior")
            c = await new_client(**who, before_login=prepare)
            p = PlayerAPI(c)
            if spectator:
                return p
            npc = await scenarios.visible_unit(p, entry=823)
            assert (
                await scenarios.accept_quest_by_title(
                    p, int(npc["guid"], 16), "Brotherhood of Thieves"
                )
                == 18
            )
            c = await scenarios.reconnect_at(
                new_client,
                c,
                name=c.character.name,
                account=c.account,
                password=c.password,
                **who,
                map_id=0,
                destination=FIELD,
                query=query,
                eventually=eventually,
            )
            p = PlayerAPI(c)
            await p.quest_info(18)
            assert await c.wait_until(lambda: bool(list(missing(p.snapshot())))), p.snapshot()[
                "quests"
            ]

            async def trace(step):
                print(step["action"], step["args"], step["status"], step["result"], flush=True)

            runner = QuestBaseline(
                p,
                None,
                None,
                tmp_path / c.character.name,
                "Collect missing quest items.",
                local_planner=LocalQuestPlanner(sustained=True),
                survival=True,
                predictive_mode="active",
                hierarchical_search=True,
                observe_step=trace,
                completion_check=lambda: (
                    "Item acquired" if scenarios.inventory_count(p, 752) else None
                ),
            )
            original = runner.advice.audit

            def log(kind, **data):
                original(kind, **data)
                records.append((kind, data))
                print(c.character.name, kind, data, flush=True)

            runner.advice.audit = log
            return p, runner

        a, teacher = await agent()
        await collect_evidence(a, teacher.local_planner)
        print("rendezvous", await a.move_to(*FIELD), flush=True)
        b, student = await agent()
        observer = await agent(spectator=True)
        src, dst = teacher.advice, student.advice
        assert await b._client.wait_until(lambda: len(peers(b.snapshot())) >= 2), peers(
            b.snapshot()
        )
        print("peers", peers(b.snapshot()), flush=True)
        async with src.watch(), dst.watch():
            dst.ask(b.snapshot())
            assert dst.job
            await dst.job
            assert dst.pending
            assert await a._client.wait_until(lambda: src.job is not None, timeout=5), a.events(
                ("chat",)
            )
            start = time.time()
            moved = await a.move_to(-8978.19, -339.318, 73.7159, max_yards=20)
            stop = time.time()
            print("movement", moved, flush=True)
            await src.job
            assert await b._client.wait_until(lambda: dst.leads, timeout=24), b.events(("chat",))
            q = b.events(("said",))[-1]
            reply = next(e for e in b.events(("chat",)) if e.get("sender_guid") == src.owner)
            print(
                "conversation",
                q["message"],
                reply["message"],
                "roundtrip",
                reply["t"] - q["t"],
                "movement window",
                start - q["t"],
                stop - q["t"],
                flush=True,
            )
            assert reply["chat_type"] == "whisper"
            heard = observer.events(("chat",))
            assert any(e["message"] == q["message"] for e in heard)
            assert not any(e["message"] == reply["message"] for e in heard)
            assert not student.local_planner.adventure.sources and not dst.verified
            assert dst.leads[(18, 752)].source == "Defias Thug"
            assert moved["result"] in ("arrived", "partial")
            assert start <= reply["t"] <= stop
        await student.run(max_decisions=25)
        assert student.report()["planner"]["calls"] == 0
        assert student.report()["completed"]
        assert any(kind == "item_tip_verified" for kind, _ in records)
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT SUM(count) AS n FROM item_instance WHERE owner_guid=%s AND item_id=%s",
            int(dst.owner, 16),
            752,
            before=saveall,
            check=lambda rows: rows and rows[0]["n"],
        )

    world(scenario, timeout=240)


def test_delayed_advice(world, settings, db, query, eventually, saveall, tmp_path):
    """Meet in person, restart separated, play during real elapsed admission delay."""
    from contextlib import AsyncExitStack
    from copy import deepcopy

    from conftest import _watch_first_character

    from wowswarm.inference.admission import InferenceAdmission
    from wowswarm.runtime import AgentTelemetry
    from wowswarm.runtime.memory import AgentMemory

    watch = os.getenv("WOWSWARM_SOCIAL_WATCH") == "1"
    who = dict(race="human", class_="warrior")
    delay = 185

    async def scenario(new_client):
        print("logs", tmp_path, flush=True)
        records = []
        steps = []

        def prepare(name):
            scenarios.seed_character(
                name,
                db=db,
                eventually=eventually,
                level=9,
                map_id=0,
                start=(-8933.54, -136.523, 83.45),
                rewarded=(783,),
            )

        async def place(c, location):
            c = await scenarios.reconnect_at(
                new_client,
                c,
                name=c.character.name,
                account=c.account,
                password=c.password,
                **who,
                map_id=0,
                destination=location,
                query=query,
                eventually=eventually,
            )
            p = PlayerAPI(c)
            await p.quest_info(18)
            assert await c.wait_until(lambda: bool(list(missing(p.snapshot()))))
            return c

        async def enroll():
            c = await new_client(**who, before_login=prepare)
            p = PlayerAPI(c)
            npc = await scenarios.visible_unit(p, entry=823)
            assert (
                await scenarios.accept_quest_by_title(
                    p, int(npc["guid"], 16), "Brotherhood of Thieves"
                )
                == 18
            )
            return c

        async def trace(step):
            steps.append((time.time(), step["action"], step["status"]))
            print("STEP", *steps[-1], step["args"], str(step["result"])[:105], flush=True)

        def runner(c, telemetry=None, admission=None):
            p = PlayerAPI(c)
            agent = QuestBaseline(
                p,
                None,
                None,
                tmp_path / c.character.name,
                "Collect missing quest items.",
                local_planner=LocalQuestPlanner(sustained=True),
                survival=True,
                predictive_mode="active",
                hierarchical_search=True,
                observe_step=trace,
                telemetry=telemetry,
                inference_admission=admission,
                completion_check=lambda: (
                    "Item acquired" if scenarios.inventory_count(p, 752) else None
                ),
            )
            original = agent.advice.audit

            def log(kind, **data):
                original(kind, **data)
                records.append((time.time(), kind, data))
                if kind == "item_question":
                    agent.advice.exchange["delay_label"] = "3 min queue test"
                print("SOCIAL", c.character.name, kind, data, flush=True)

            agent.advice.audit = log
            return agent

        a = await place(await enroll(), (-8967.9, -341.27, 72.71))
        await collect_evidence(PlayerAPI(a), runner(a).local_planner)
        meeting = (-8872.65, -57.98, 86.31)
        a = await place(a, meeting)
        b = await place(await enroll(), meeting)
        for c, other in ((a, b), (b, a)):
            p = PlayerAPI(c)
            assert await c.wait_until(
                lambda other=other, p=p: other.character.name in peers(p.snapshot()).values()
            )
            root = tmp_path / c.character.name
            root.mkdir(exist_ok=True)
            memory = AgentMemory(
                root / "memory.sqlite", p.snapshot()["character"]["guid"], root / "episodes"
            )
            memory.observe_snapshot(p.snapshot())
        print("MET", a.character.name, b.character.name, flush=True)
        a = await place(a, (-9462.66, 16.19, 57.05))
        b = await place(b, (-8852.26, -88.30, 83.41))
        assert not peers(PlayerAPI(b).snapshot())
        gate = InferenceAdmission(slots=1, agents=2, planner_timeout=300, background_timeout=155)
        teacher = runner(a, admission=gate)
        assert teacher.advice.verified[752]
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(teacher.advice.watch())
            telemetry = await stack.enter_async_context(
                AgentTelemetry.session(b, settings.dashboard_url if watch else None)
            )
            student = runner(b, telemetry, gate)
            assert student.advice.contacts[teacher.advice.owner]["name"] == a.character.name
            original = student.local_planner.choose
            comparisons = []

            def compare(state, entries, selectors, effects, model=None, **kwargs):
                policy = student.local_planner
                control = None
                if student.advice.leads:
                    shadow = LocalQuestPlanner(sustained=True)
                    shadow.attempts = policy.attempts.copy()
                    shadow.recent_uses = policy.recent_uses.copy()
                    shadow.adventure = deepcopy(policy.adventure, {id(student.advice): None})
                    control = shadow.choose(state, entries, selectors, effects, model, **kwargs)[0]
                answer = original(state, entries, selectors, effects, model, **kwargs)
                if control and answer[0]:
                    trial = answer[0]
                    comparisons.append((control.skill, control.inputs, trial.skill, trial.inputs))
                    print("COMPARE", comparisons[-1], flush=True)
                return answer

            student.local_planner.choose = compare
            if watch:
                await _watch_first_character(b, settings.dashboard_url)
            async with asyncio.TaskGroup() as group:
                play = group.create_task(student.run(max_decisions=150))
                # Queue behind the current writing call, before the recipient can answer.
                assert await b.wait_until(
                    lambda: gate.snapshot()["background_active"] == 1, timeout=30
                )
                async with gate.lease("occupied", planner=True):
                    assert await a.wait_until(
                        lambda: gate.snapshot()["background_queued"] == 1, timeout=35
                    ), records
                    q = next(
                        e
                        for e in PlayerAPI(a).events(("chat",))
                        if e.get("sender_guid") == student.character
                    )
                    assert q["chat_type"] == "whisper"
                    print("QUEUED", q["t"], q["message"], flush=True)
                    await asyncio.sleep(delay)
                    assert not play.done()
                assert await b.wait_until(
                    lambda: any(k == "item_tip" for _, k, _ in records), timeout=50
                ), records
                reply = next(
                    e
                    for e in PlayerAPI(b).events(("chat",))
                    if e.get("sender_guid") == teacher.character
                )
                played = [
                    (t, skill)
                    for t, skill, status in steps
                    if q["t"] < t < reply["t"] and status == "done" and skill != "wait"
                ]
                print(
                    "RECEIVED",
                    reply["message"],
                    "delay",
                    reply["t"] - q["t"],
                    "steps",
                    len(played),
                    flush=True,
                )
                assert reply["t"] - q["t"] >= delay and len(played) >= 3
                assert (
                    len([1 for _, k, d in records if k == "item_question" and d["quest"] == 18])
                    == 1
                )
                assert await b.wait_until(
                    lambda: any(
                        (left, prior) != (right, args)
                        and right == "explore_for"
                        and args.get("target") == "Defias Thug"
                        for left, prior, right, args in comparisons
                    ),
                    timeout=70,
                ), comparisons
                assert await b.wait_until(
                    lambda: any(
                        t > reply["t"] and skill == "explore_for" and status == "done"
                        for t, skill, status in steps
                    ),
                    timeout=70,
                )
                # Stay attached through the fight and any further pulls needed for a drop.
                await asyncio.wait_for(play, timeout=200)
            assert student.report()["planner"]["calls"] == 0
            assert student.report()["completed"], steps[-5:]
            verified = next(
                d
                for _, kind, d in records
                if kind == "item_tip_verified"
                and d["item"] == "Red Burlap Bandana"
                and d["speaker"] == a.character.name
            )
            player = PlayerAPI(b)
            receipt = next(
                e for e in player.events(("loot_opened",)) if e["sequence"] == verified["sequence"]
            )
            assert receipt["event_source"] == "SMSG_LOOT_RESPONSE"
            assert receipt["loot_source"]["entry"] == 38
            assert any(i["item"] == 752 for i in receipt["items"])
            guid = f"0x{receipt['guid']:016X}"
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT SUM(count) AS n FROM item_instance WHERE owner_guid=%s AND item_id=%s",
                int(student.character, 16),
                752,
                before=saveall,
                check=lambda rows: rows and rows[0]["n"],
            )
            # A second Thug can join the pull. Defense can kill it and its
            # corpse can be the first to yield the item. Verify both identities.
            hits = {
                e["target"]
                for e in player.events(("melee",))
                if e.get("attacker") == student.character
                and e.get("target_name") == verified["source"]
                and e.get("damage", 0) > 0
                and reply["t"] < e["t"] <= receipt["t"]
            }
            kills = {
                e["guid"]
                for e in player.events(("unit_changed",))
                if e.get("guid") in hits
                and e.get("health") == 0
                and e.get("claim") == "ours"
                and reply["t"] < e["t"] <= receipt["t"]
            }
            assert guid in kills, (guid, hits, kills)
            assert any(
                action == "fight" and args["target"] in kills for _, _, action, args in comparisons
            ), comparisons
            assert any(
                reply["t"] < t <= receipt["t"] and skill == "fight" and status == "done"
                for t, skill, status in steps
            )
            print("THUG KILLS", sorted(kills), flush=True)
            print("VERIFIED", b.character.name, guid, verified, rows, flush=True)
            print("SUMMARY", len(played), comparisons[:3], flush=True)

    world(scenario, timeout=540)


@pytest.mark.parametrize("words_only", [False, True], ids=["with-point", "bearing-only"])
def test_quest_directions(
    world, settings, query, eventually, saveall, tmp_path, monkeypatch, words_only
):
    """Natural directions must change a real action and lead to a saved reward."""
    import json
    import math
    import re

    from conftest import _watch_first_character
    from test_m2_quests import approach_visible_npc
    from test_phase3_quest_experience import saved_result

    from wowswarm.runtime import AgentTelemetry
    from wowswarm.runtime.memory import AgentMemory

    watch = os.getenv("WOWSWARM_SOCIAL_WATCH") == "1"
    who = dict(race="dwarf", class_="hunter")
    quest, target = 233, "Talin Keeneye"

    # Only this test restricts the conversation format. The listener gets
    # the normal prompt and must interpret the actual chat packet.
    from wowswarm.evaluation import quest_directions
    from wowswarm.evaluation.quest_skills import EXPLORATION_HEADINGS

    if words_only:
        monkeypatch.setitem(
            quest_directions.TASKS,
            "ask",
            "Ask a fellow player for directions from where you met, in a short question "
            "including the exact target name. No coordinates.",
        )
        monkeypatch.setitem(
            quest_directions.TASKS,
            "answer",
            "Write a single friendly line under 200 characters using your own sightings. "
            "Include the exact destination name. Give a compass direction and approximate distance "
            "from where you met when available. Do not invent roads or landmarks. No coordinates "
            "or IDs. If you cannot help, return an empty message.",
        )

    async def scenario(new_client):
        a = await new_client(**who)
        b = await new_client(**who)
        learner = PlayerAPI(b)
        for c, other in ((a, b), (b, a)):
            p = PlayerAPI(c)
            assert await c.wait_until(
                lambda p=p, other=other: other.character.name in peers(p.snapshot()).values()
            )
            root = tmp_path / c.character.name
            root.mkdir(exist_ok=True)
            memory = AgentMemory(
                root / "memory.sqlite", p.snapshot()["character"]["guid"], root / "episodes"
            )
            memory.observe_snapshot(p.snapshot())
        print("MET", a.character.name, b.character.name, flush=True)

        # Only stage the witness. Its answer must come from a real sighting.
        [place] = query(
            "mangos",
            "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
            "FROM creature c JOIN creature_template t ON t.entry=c.id "
            "WHERE c.map=0 AND t.name=%s LIMIT 1",
            target,
        )
        a = await scenarios.reconnect_at(
            new_client,
            a,
            name=a.character.name,
            account=a.account,
            password=a.password,
            **who,
            map_id=0,
            destination=(place["x"] + 2, place["y"], place["z"]),
            query=query,
            eventually=eventually,
        )
        helper = PlayerAPI(a)
        assert await a.wait_until(
            lambda: any(u.get("name") == target for u in helper.snapshot()["nearby"])
        )
        root = tmp_path / a.character.name
        memory = AgentMemory(
            root / "memory.sqlite", helper.snapshot()["character"]["guid"], root / "episodes"
        )
        memory.observe_snapshot(helper.snapshot())
        from wowswarm.evaluation.local_social import ItemAdvice

        def log(kind, **data):
            print(a.character.name, kind, data, flush=True)

        teacher = ItemAdvice(
            helper,
            log,
            root / "item-sources.json",
            os.environ["WOWSWARM_SOCIAL_MODEL"],
            memory=memory,
        )
        giver = await approach_visible_npc(learner, "Sten Stoutarm")
        assert (await learner.talk_to(giver))["result"] == "opened"
        await learner.quest_info(quest)
        assert (await learner.accept_quest(giver, quest))["result"] == "accepted"
        state = learner.snapshot(radius=None)
        assert not any(u.get("name") == target for u in state["nearby"])
        assert not state.get("minimap_turn_ins") and not peers(state)
        print("ACCEPTED", state["quests"][quest].get("objective_text"), flush=True)

        async def trace(step):
            print(
                "STEP",
                step["action"],
                step["args"],
                step["status"],
                str(step["result"])[:140],
                flush=True,
            )

        async with (
            teacher.watch(),
            AgentTelemetry.session(b, settings.dashboard_url if watch else None) as telemetry,
        ):
            runner = QuestBaseline(
                learner,
                None,
                None,
                tmp_path / b.character.name,
                "Earn a quest reward.",
                local_planner=LocalQuestPlanner(sustained=True),
                survival=True,
                predictive_mode="active",
                hierarchical_search=True,
                observe_step=trace,
                telemetry=telemetry,
                completion_check=lambda: (
                    "Rewarded"
                    if any(
                        e.get("quest_id") == quest
                        and e["event_source"] == "SMSG_QUESTGIVER_QUEST_COMPLETE"
                        for e in learner.events(("quest_rewarded",))
                    )
                    else None
                ),
            )
            original = runner.advice.audit

            def record(kind, **data):
                original(kind, **data)
                print(b.character.name, kind, data, flush=True)

            runner.advice.audit = record
            assert not runner.memory.search("world", target, kinds=("npc",))[0]
            if watch:
                await _watch_first_character(b, settings.dashboard_url)
            await asyncio.wait_for(runner.run(max_decisions=30), timeout=160)
            assert runner.report()["planner"]["calls"] == 0
            assert runner.report()["completed"]
            saved = await saved_result(eventually, saveall, b.guid, quest, rewarded=True)
            print("REWARDED", b.character.name, saved, flush=True)
            assert saved["rewarded"] == 1
            audit = [json.loads(line) for line in runner.audit_path.read_text().splitlines()]

            def evidence(kind, **fields):
                matches = [
                    e
                    for e in audit
                    if e["kind"] == kind and all(e.get(k) == v for k, v in fields.items())
                ]
                assert matches, (
                    kind,
                    fields,
                    [e for e in audit if e["kind"].startswith("location_")],
                )
                return matches[0]

            question = evidence("location_question")
            assert question["channel"] == "whisper" and question["recipient"] == a.character.name
            tip = evidence("location_tip", active=True, target=target)
            replies = [
                e["message"]
                for e in learner.events(("chat",))
                if e["sequence"] == tip["sequence"]
                and e["sender_guid"] == teacher.owner
                and e["chat_type"] == "whisper"
            ]
            assert replies and tip["actions"]
            chosen = evidence("advice_selected", sequence=tip["sequence"])
            call = dict(skill=chosen["skill"], args=chosen["args"])
            proposed = tip["actions"][chosen["index"]]
            if words_only:
                assert "point" not in tip and call == proposed
                assert not re.search(r"[-+]?\d+(?:\.\d+)?[, ]+[-+]?\d", replies[0])
                assert not any(e.get("evidence") == "player directions" for e in audit)
                assert chosen["without_proposal"] and chosen["without_proposal"] != call
            else:
                assert proposed == dict(skill="explore_for", args=dict(target=target))
                assert call == dict(skill="explore_for", args=dict(target=target, quest=quest))
                used = evidence(
                    "search_waypoint_proposed", evidence="player directions", target=target
                )
                assert used["region"] == tip["point"][:2]
                assert chosen["t"] <= used["t"]
            ran = evidence("advice_result", sequence=tip["sequence"], **call)
            # Confirm the actual motion, independently of a skill's return status.
            before = [e for e in audit if e["kind"] == "step" and e["t"] <= chosen["t"]]
            start = (
                before[-1]["position"]
                if before
                else [state["character"]["position"][k] for k in ("x", "y")]
            )
            executed = next(
                e
                for e in audit
                if e["kind"] == "step"
                and e["t"] >= chosen["t"]
                and e["action"] == call["skill"]
                and e["args"] == call["args"]
            )

            delta = [v - u for u, v in zip(start, executed["position"], strict=True)]
            if words_only:
                angle = math.radians(EXPLORATION_HEADINGS[call["args"]["heading"]])
                assert delta[0] * math.cos(angle) + delta[1] * math.sin(angle) > 5, (chosen, delta)
            else:
                point = tip["point"][:2]
                assert math.dist(executed["position"], point) + 5 < math.dist(start, point)
            print("MOVED", delta, flush=True)
            confirmed = evidence(
                "location_tip_observed" if words_only else "location_tip_verified", target=target
            )
            assert question["t"] <= tip["t"] <= chosen["t"] <= ran["t"] <= confirmed["t"]
            print("DIRECTIONS", chosen, ran, confirmed, flush=True)

    world(scenario, timeout=240)


def test_live_blocker_consultation(world, settings, query, eventually, saveall, tmp_path):
    """An actual stall, a busy shared queue, and a model-originated change to local play."""
    import json
    import math

    from conftest import _watch_first_character
    from test_exploration import REMOTE
    from test_phase3_quest_experience import saved_result

    from wowswarm.inference.admission import ProcessSocialAdmission
    from wowswarm.runtime import AgentTelemetry

    fast = os.getenv("WOWSWARM_CONSULT_FAST") == "1"
    map_id, race, quest, _, giver, start, prerequisite = REMOTE["report"]
    watch = os.getenv("WOWSWARM_SOCIAL_WATCH") == "1"

    def prepare(name):
        guid = eventually(
            "characters", "SELECT guid FROM characters WHERE name=%s AND online=0", name
        )[0]["guid"]
        query(
            "characters",
            "UPDATE characters SET level=6,health=65535,map=%s,"
            "position_x=%s,position_y=%s,position_z=%s WHERE guid=%s AND online=0",
            map_id,
            *start,
            guid,
        )
        if prerequisite:
            query(
                "characters",
                "INSERT INTO character_queststatus (guid,quest,status,rewarded) VALUES (%s,%s,1,1)",
                guid,
                prerequisite,
            )

    async def scenario(new_client):
        client = await new_client(race=race, class_="warrior", before_login=prepare)
        player = PlayerAPI(client)
        await asyncio.sleep(2)
        assert (await player.talk_to(giver))["result"] == "opened"
        await player.quest_details(giver, quest)
        assert (await player.accept_quest(giver, quest))["result"] == "accepted"
        await player.quest_info(quest)
        print("ACCEPTED", client.character.name, quest, flush=True)
        movement = []
        areas = set()
        initial_xp = query("characters", "SELECT xp FROM characters WHERE guid=%s", client.guid)[0][
            "xp"
        ]

        async def verify_step(step):
            location = step["after"].get("location") or {}
            areas.add(location.get("subzone"))
            print(
                "STEP",
                step["action"],
                step["args"],
                step["status"],
                step["result"],
                location,
                flush=True,
            )
            if not runner.consultant.chosen or any(v > 5 for v in movement):
                return
            _, skill, args = runner.consultant.chosen
            if (step["action"], step["args"]) != (skill, args):
                return
            before = [step["before"]["position"][axis] for axis in "xy"]
            after = [step["after"]["position"][axis] for axis in "xy"]
            [saved] = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT position_x AS x,position_y AS y FROM characters WHERE guid=%s",
                client.guid,
                before=saveall,
                check=lambda rows: (
                    bool(rows) and math.dist(after, [rows[0]["x"], rows[0]["y"]]) < 4
                ),
            )
            yards = math.dist(before, [saved["x"], saved["y"]])
            movement.append(yards)
            print("SERVER MOVEMENT", skill, args, before, saved, yards, flush=True)

        gate = ProcessSocialAdmission(tmp_path / ".social-admission")
        async with AgentTelemetry.session(
            client, settings.dashboard_url if watch else None
        ) as telemetry:
            runner = QuestBaseline(
                player,
                None,
                None,
                tmp_path / client.character.name,
                "Earn a quest reward.",
                local_planner=LocalQuestPlanner(sustained=True),
                inference_admission=gate,
                survival=True,
                predictive_mode="active",
                telemetry=telemetry,
                observe_step=verify_step,
                completion_check=lambda: (
                    "Rewarded"
                    if any(
                        e.get("quest_id") == quest
                        and e["event_source"] == "SMSG_QUESTGIVER_QUEST_COMPLETE"
                        for e in player.events(("quest_rewarded",))
                    )
                    else None
                ),
            )
            if fast:
                runner.local_planner.adventure.stall_seconds = 10
            if watch:
                await _watch_first_character(client, settings.dashboard_url)
            # Simulate a competing social request in another process. No forced
            # stall, target hints, gameplay actions or mocked model responses.
            busy = ProcessSocialAdmission(tmp_path / ".social-admission")
            task = asyncio.create_task(runner.run(max_decisions=160))
            rows = []
            try:
                async with asyncio.timeout(720):
                    async with busy.lease("peer", planner=False, lane="social"):
                        while not runner.consultant.job and not task.done():
                            await asyncio.sleep(0.25)
                        if not fast:
                            await asyncio.sleep(18)
                    while True:
                        rows = [
                            json.loads(line) for line in runner.audit_path.read_text().splitlines()
                        ]
                        if task.done() or any(
                            r["kind"] == "consultation_failed"
                            or (
                                r["kind"] == "subgoal_finished"
                                and not r["follow_up"]
                                and r["reason"] != "steps verified"
                            )
                            for r in rows
                        ):
                            break
                        await asyncio.sleep(0.5)
                    if task.done():
                        task.result()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        def first(kind):
            matches = [r for r in rows if r["kind"] == kind]
            assert matches, (kind, [r for r in rows if r["kind"].startswith("consultation_")])
            return matches[0]

        queued = first("consultation_queued")
        advice = first("consultation_advice")
        selected = first("consultation_selected")
        result = first("consultation_result")
        print("CONSULT", queued, advice["advice"], selected, result, flush=True)
        assert first("local_stall")["seconds"] >= (10 if fast else 90)
        if not fast:
            assert first("consultation_admitted")["queue_seconds"] >= 15
        assert any(
            queued["t"] < r["t"] < advice["t"]
            and r["kind"] == "step"
            and r["status"] in ("progress", "done")
            for r in rows
        )
        assert advice["reads"] and advice["actions"]
        assert selected["without_proposal"] != dict(skill=selected["skill"], args=selected["args"])
        assert result["episode"] == queued["episode"]
        assert (result["skill"], result["args"]) == (selected["skill"], selected["args"])
        assert any(v > 5 for v in movement)
        assert 1 <= len([r for r in rows if r["kind"] == "consultation_queued"]) <= 3
        assert first("subgoal_started")
        assert len([r for r in rows if r["kind"] == "consultation_result"]) >= 2
        assert "Goldshire" in areas, areas
        assert runner.report()["completed"]
        saved = await saved_result(eventually, saveall, client.guid, quest, rewarded=True)
        print("REWARDED", client.character.name, saved, flush=True)
        assert saved["rewarded"] == 1 and saved["xp"] > initial_xp
        assert fast or any(
            queued["t"] < r["t"] < first("consultation_admitted")["t"] and r["kind"] == "step"
            for r in rows
        )
        assert runner.report()["planner"]["calls"] == 0

    world(scenario, timeout=810)
