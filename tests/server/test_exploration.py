"""Paired live search benchmark. Only the search policy differs between arms."""

import asyncio
import json
import math
import os
import random
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from wowswarm.evaluation.outcome_policy import PredictivePolicy
from wowswarm.evaluation.quest_skills import QuestSkills, active_attackers
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend
from wowswarm.player import PlayerAPI
from wowswarm.runtime.library import SkillLibrary
from wowswarm.runtime.outcome_replay import load_foundation
from wowswarm.runtime.scheduler import ReactionScheduler, Skill, SkillRef, SkillStop
from wowswarm.runtime.search_learning import VISION_WAYPOINT_SCHEMA, SearchLearner
from wowswarm.runtime.search_map import SearchMap
from wowswarm.runtime.transitions import Transitions, examples

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]
LIMIT = 180
# Positions are recorded player starts and observed givers only. No target locations.
CASES = {
    "sarvis": (
        0,
        "warrior",
        363,
        "Shadow Priest Sarvis",
        "undead",
        1,
        "Undertaker Mordo",
        (1678.99, 1667.86),
        [(1712.99, 1642.86, 124.19), (1879.99, 1784.86, 127.16)],
    ),
    "mcbride": (
        0,
        "warrior",
        783,
        "Marshal McBride",
        "human",
        1,
        "Deputy Willem",
        (-8933.54, -136.52),
        [(-8773.54, -136.52, 82.64), (-8773.54, -56.52, 92.81)],
    ),
    "talin": (
        0,
        "warrior",
        233,
        "Talin Keeneye",
        "dwarf",
        3,
        "Sten Stoutarm",
        (-6214.85, 328.18),
        [(-6124.85, 538.18, 403.24), (-6221.53, 511.99, 386.23)],
    ),
    "fipps": (
        0,
        "warrior",
        6395,
        "Samuel Fipps",
        "undead",
        5,
        "Novice Elreth",
        (1847.73, 1638.65),
        [(2122.32, 1352, 58.41), (1821.62, 1540.88, 93.84)],
    ),
    # Held-out cases with one recorded start each.
    "griknir": (
        0,
        "warrior",
        218,
        "Grik'nir the Cold",
        "dwarf",
        5,
        "Grelin Whitebeard",
        (-6363.0, 567.09),
        [(-6401.02, 228.32, 407.47)],
    ),
    "dughan": (
        0,
        "warrior",
        54,
        "Marshal Dughan",
        "human",
        5,
        "Marshal McBride",
        (-8902.59, -162.61),
        [(-9384.02, -89.71, 62.91)],
    ),
    "llane": (
        0,
        "warrior",
        3100,
        "Llane Beshere",
        "human",
        1,
        "Marshal McBride",
        (-8902.59, -162.61),
        [(-8750.93, -45.27, 92.29)],
    ),
    "iverron": (
        1,
        "warrior",
        4495,
        "Iverron",
        "night_elf",
        4,
        "Dirania Silvershine",
        (10407.2, 713.79),
        [(10641.63, 952.97, 1323.39)],
    ),
    "thorgas": (
        0,
        "hunter",
        3108,
        "Thorgas Grimson",
        "dwarf",
        1,
        "Sten Stoutarm",
        (-6214.85, 328.18),
        [(-6214.85, 328.18, 383.49)],
    ),
}


class CountedBackend(OpenAICompatibleBackend):
    calls = 0

    async def complete(self, messages, **kwargs):
        content = messages[-1]["content"]
        images = [
            part for part in content if isinstance(part, dict) and part.get("type") == "image_url"
        ]
        assert len(images) == 3, (
            f"Expected local, zone and continent player maps, got {len(images)} images. "
            "Check WOWSWARM_DATA_DIR/dashboard/zone-art before comparing search policies."
        )
        self.calls += 1
        return await super().complete(messages, **kwargs)


@pytest.mark.parametrize("policy", ["vision", "local"])
@pytest.mark.parametrize(
    "case,index",
    [(case, index) for case, settings in CASES.items() for index in range(len(settings[-1]))],
)
def test_exploration(world, query, eventually, tmp_path, policy, index, case):
    run_search(world, query, eventually, tmp_path, policy, index, case)


# Only the giver position is used to stage each disposable character.
REMOTE = {
    "mail": (0, "dwarf", 233, "Talin Keeneye", "Sten Stoutarm", (-6214.85, 328.18, 383.67), None),
    "report": (0, "human", 54, "Marshal Dughan", "Marshal McBride", (-8902.59, -162.61, 82.02), 21),
    "delivery": (
        1,
        "night_elf",
        2159,
        "Innkeeper Keldamyr",
        "Porthannius",
        (10214.3, 700.55, 1360.68),
        None,
    ),
    "friend": (
        1,
        "night_elf",
        4495,
        "Iverron",
        "Dirania Silvershine",
        (10407.2, 713.79, 1321.7),
        None,
    ),
    "village": (
        1,
        "orc",
        805,
        "Master Gadrin",
        "Zureetha Fargaze",
        (-629.05, -4228.06, 38.23),
        794,
    ),
}


@pytest.mark.parametrize("policy", ["local", "hierarchical", "shadow", "active", "experienced"])
@pytest.mark.parametrize("case", REMOTE)
def test_remote(world, query, eventually, tmp_path, policy, case, saveall):
    run_search(world, query, eventually, tmp_path, policy, 0, case, saveall)


def run_search(world, query, eventually, tmp_path, policy, index, case, saveall=None):
    if not (report := os.environ.get("WOWSWARM_EXPLORATION_REPORT")):
        pytest.skip("set WOWSWARM_EXPLORATION_REPORT to run the paired benchmark")
    source = os.environ.get("WOWSWARM_EXPLORATION_TRAINING", "shadow")
    if source not in {"active", "shadow"}:
        raise ValueError("Expected active or shadow training arm")
    training = Path(report) / f"{case}-{index}-{source}.sqlite"
    if policy == "experienced" and not training.is_file():
        pytest.skip(f"run the disposable {source} trial for this case first")
    remote = case in REMOTE
    limit = 300 if remote else LIMIT
    if remote:
        map_id, race, quest, target, giver, start, prerequisite = REMOTE[case]
        class_, level, anchor = "warrior", 6, start[:2]
    else:
        map_id, class_, quest, target, race, level, giver, anchor, starts = CASES[case]
        start = starts[index]
    output = Path(report) / f"{case}-{index}-{policy}.json"
    output.parent.mkdir(parents=True, exist_ok=True)

    def prepare(name):
        guid = eventually(
            "characters", "SELECT guid FROM characters WHERE name=%s AND online=0", name
        )[0]["guid"]
        query(
            "characters",
            "UPDATE characters SET level=%s,health=65535,map=%s,"
            "position_x=%s,position_y=%s,position_z=%s,orientation=0 "
            "WHERE guid=%s AND online=0",
            level,
            map_id,
            *start,
            guid,
        )
        if remote:
            if prerequisite:
                query(
                    "characters",
                    "INSERT INTO character_queststatus (guid,quest,status,rewarded) "
                    "VALUES (%s,%s,1,1)",
                    guid,
                    prerequisite,
                )
            return
        query(
            "characters",
            "INSERT INTO character_queststatus (guid,quest,status) VALUES (%s,%s,3)",
            guid,
            quest,
        )

    async def scenario(new_client):
        client = await new_client(race=race, class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        if remote:
            await asyncio.sleep(2)
            opened = await player.talk_to(giver)
            assert opened["result"] == "opened", opened
            await player.quest_details(giver, quest)
            accepted = await player.accept_quest(giver, quest)
            assert accepted["result"] == "accepted", accepted
        await player.quest_info(quest)
        await asyncio.sleep(2)
        snap = player.snapshot(radius=None)
        assert quest in snap["quest_log"] and snap["quests"][quest]["details"]
        assert not SearchMap._seen(target.casefold(), snap), "target already visible at start"
        assert not any(e.get("name") == target for e in player.events(("appeared", "identified")))
        assert math.dist(start, (client.position.x, client.position.y, client.position.z)) < 2
        if remote:
            assert not snap["minimap_turn_ins"]
        trace = []

        def record(kind, **fields):
            if remote:
                print(kind, fields, flush=True)
            trace.append(dict(kind=kind, seconds=round(time.monotonic() - began, 2), **fields))

        backend = None
        if policy == "vision":
            backend = CountedBackend(
                InferenceSettings(
                    base_url=os.environ.get("WOWSWARM_VISION_URL", "http://127.0.0.1:11434/v1"),
                    model="qwen2.5vl:3b",
                    temperature=0,
                    timeout=40,
                    reasoning_effort="none",
                ),
                response_schema=VISION_WAYPOINT_SCHEMA,
            )
            search = SearchMap(
                player, tmp_path / "map.json", SearchLearner(backend, record, player_view=True)
            )
        elif policy in {"hierarchical", "active", "shadow", "experienced"}:
            search = SearchMap(
                player, tmp_path / "map.json", hierarchical_search=True, record=record
            )
        else:
            search = SearchMap(player, tmp_path / "map.json", local_exploration=True, record=record)
        history = None
        if policy in ("active", "shadow", "experienced"):
            prior = os.environ.get("WOWSWARM_TEST_FOUNDATION")
            history = Transitions(
                tmp_path / "transitions.sqlite",
                player,
                snap["character"]["guid"],
                foundation=load_foundation(Path(prior) if prior else None),
            )
            history.db.execute("PRAGMA application_id=0x54524941")
            # This is the same experimental agent after a character reset.
            # Only the offline fixture may restore the earlier disposable arm.
            if policy == "experienced":
                with closing(
                    sqlite3.connect(training.resolve().as_uri() + "?mode=ro", uri=True)
                ) as db:
                    assert db.execute("PRAGMA application_id").fetchone()[0] == 0x54524941
                    prior_examples = list(examples(db))
                    assert prior_examples
                    for sample in prior_examples:
                        history.model.learn(sample)
            search.exploration.predictions = PredictivePolicy(
                history, "shadow" if policy == "shadow" else "active", rng=random.Random(42)
            )
        if not remote:
            search.anchors[quest] = (map_id, anchor, giver)
        search.available(snap)
        if remote:
            assert quest in search.anchors, search.anchors
            print(case, policy, snap["quests"][quest]["details"], flush=True)
        skills = QuestSkills({})
        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {
                "follow_road_segment": lambda _: Skill(
                    "follow_road_segment", skills.follow_road_segment
                ),
            },
        )
        library.save(
            SkillRef("follow_road_segment", search.movement_revision), "follow_road_segment"
        )
        scheduler = ReactionScheduler(
            player,
            {
                name: getattr(player, name)
                for name in ("move_to", "follow_road", "project_walkable", "can_route_to")
            },
            library=library,
            transitions=history,
            stops={
                "explore_for": SkillStop(
                    ("attack_started", "unit_changed"),
                    lambda now, _: now["character"]["in_combat"],
                    "combat",
                )
            },
        )
        skill = Skill("explore_for", search.search)

        async def drive():
            while True:
                if player.snapshot()["character"]["in_combat"]:
                    await asyncio.sleep(0.2)
                    continue
                result = await scheduler.run(skill, target=target, quest=quest)
                record("result", status=result.status, reason=result.reason)
                await asyncio.sleep(0.25)

        began = time.monotonic()
        task = asyncio.create_task(drive())
        status = "timeout"
        attacked = None
        dot = None
        points = [start]
        try:
            while time.monotonic() - began < limit:
                if task.done():
                    await task
                assert not client.closed.is_set()
                now = player.snapshot(radius=None)
                if history and history.pending:
                    history.follow(now)
                ch = now["character"]
                position = tuple(ch["position"][axis] for axis in "xyz")
                if position != points[-1]:
                    points.append(position)
                if not ch["alive"]:
                    status = "death"
                    break
                if dot is None and any(d.get("name") == target for d in now["minimap_turn_ins"]):
                    dot = round(time.monotonic() - began, 2)
                if search._seen(target.casefold(), now):
                    status = "discovered"
                    break
                # Same basic defense for both arms, never initiate a pull.
                attackers = active_attackers(now) if ch["in_combat"] else []
                victim = next(iter(attackers), None)
                if not victim:
                    attacked = None
                elif victim["guid"] != attacked:
                    attacked = victim["guid"]
                    await player.attack(int(attacked, 16))
                await asyncio.sleep(0.1)
        finally:
            elapsed = time.monotonic() - began
            end = (client.position.x, client.position.y, client.position.z)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        points.append(end)
        row = dict(
            case=case,
            index=index,
            policy=policy,
            target=target,
            level=level,
            status=status,
            seconds=round(elapsed, 2),
            distance=round(sum(map(math.dist, points, points[1:])), 2),
            deaths=int(status == "death"),
            calls=backend.calls if backend else 0,
            character=client.character.name,
            points=points,
            trace=trace,
            anchor=anchor,
            details=snap["quests"][quest]["details"],
        )
        if remote:
            row["first_dot"] = dot
            row["rewarded"] = False
            if status == "discovered":
                # Both policies stop at first visual contact. Only then run the same handoff.
                npc = next(n for n in now["nearby"] if n.get("name") == target)
                pos = npc["position"]
                moved = await player.move_to(*(pos[k] for k in "xyz"))
                row["approach"] = moved["result"]
                if moved["result"] == "arrived":
                    guid = int(npc["guid"], 16)
                    opened = await player.complete_quest(guid, quest)
                    row["dialog"] = opened.get("kind") or opened.get("reason")
                    if opened.get("kind") == "offer_reward":
                        reward = await player.choose_reward(guid, quest, 0)
                        row["reward"] = reward["result"]
                        if reward["result"] == "rewarded":
                            await asyncio.to_thread(
                                eventually,
                                "characters",
                                "SELECT q.rewarded FROM character_queststatus q "
                                "JOIN characters c ON c.guid=q.guid "
                                "WHERE c.name=%s AND q.quest=%s AND q.rewarded=1",
                                client.character.name,
                                quest,
                                before=saveall,
                            )
                            row["rewarded"] = True
        if search.exploration:
            search.exploration.save()
            row["search_history"] = json.loads(search.exploration.path.read_text())
        if history:
            row["prediction"] = search.exploration.predictions.summary()
            if policy == "experienced":
                row["training_arm"] = source
                row["saved_examples"] = len(prior_examples)
            assert history.total > 0
            assert history.db.execute(
                "SELECT count(*) FROM decisions WHERE dispatched IS NOT NULL"
            ).fetchone()[0]
            history.db.close()

            shutil.copyfile(tmp_path / "transitions.sqlite", output.with_suffix(".sqlite"))
        output.write_text(json.dumps(row, indent=2))
        assert any(t["kind"] == "search_waypoint_proposed" for t in trace), trace[:4]
        if backend:
            assert backend.calls

    world(scenario, timeout=limit + 90)
