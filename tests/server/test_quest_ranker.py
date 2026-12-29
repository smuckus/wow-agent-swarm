"""Opt-in live measurements. The fixture handles acceptance, staging and reward."""

import asyncio
import json
import os
import runpy
from pathlib import Path

import pytest
import test_m2_quest_objectives as scenarios
from test_m2_quest_objectives import taming_start as taming_start

from wowswarm.evaluation.quest_actions import action

pytestmark = [
    pytest.mark.server,
    pytest.mark.long_scenario,
    pytest.mark.skipif(
        not os.getenv("WOWSWARM_RANKER_ROOT"), reason="requires trained local ranker artifacts"
    ),
]


@pytest.fixture(scope="module")
def policies():
    import torch

    torch.set_num_threads(2)
    root = Path(os.environ["WOWSWARM_RANKER_ROOT"])
    code = runpy.run_path(str(Path(__file__).parents[2] / "scripts/quest-ranker.py"))
    return code["methods"](
        root / "quest-items/minilm", root / "objective-reader/run", root / "action-ranker/run"
    ), code["order"]


class NoChoice(Exception):
    pass


def document(info):
    return dict(
        title=info["title"],
        objective=info.get("objective_text") or "",
        details=info.get("details") or "",
        lines=info.get("objective_texts") or [],
    )


def select(policies, method, info, complete, candidates):
    scorers, order = policies
    scores = scorers[method](document(info), complete, candidates)
    indices = order(method, scores)
    print(
        "DECISION",
        json.dumps(
            dict(
                method=method,
                quest=info["title"],
                options=[
                    (a["target"], a["alive"], round(v, 4))
                    for a, v in zip(candidates, scores, strict=True)
                ],
                ranking=indices,
            )
        ),
        flush=True,
    )
    if not indices:
        raise NoChoice
    return indices[0]


@pytest.mark.parametrize("method", ["ranker", "extractor", "regex"])
@pytest.mark.parametrize("scenario", ["corpse", "proximity", "channel"])
def test_supplied_tool(
    world, settings, query, eventually, db, gm, saveall, taming_start, policies, method, scenario
):
    async def decide(player):
        [quest] = player.snapshot()["quest_log"]
        info = await player.quest_info(quest)
        assert info["result"] == "read"
        item = await scenarios.inventory_item(player, info["source_item_id"])
        activation = item["activation"]
        units = sorted(
            (
                u
                for u in player.snapshot(radius=None)["nearby"]
                if u["type"] == "creature" and u.get("name")
            ),
            key=lambda u: u["distance"],
        )
        # A duplicate name/state has the same relevance. Bind its nearest visible GUID.
        unique = {}
        for u in units:
            unique.setdefault((u["name"], u["alive"]), u)
        candidates = [
            action(
                "use", name, alive, item["name"], activation["description"], activation["implicit"]
            )
            for name, alive in unique
        ]
        assert candidates
        chosen = await asyncio.to_thread(select, policies, method, info, False, candidates)
        target = list(unique.values())[chosen]
        guid = int(target["guid"], 16)
        print("PICK", target["name"], target["alive"], target["distance"], flush=True)
        if target["distance"] > 4:
            moved = await player.move_to(*scenarios.position(target))
            print("MOVE", moved["result"], flush=True)
        used = await player.use_item(
            int(item["guid"], 16), None if activation["implicit"] else guid
        )
        print("USE", used, flush=True)
        return used

    try:
        if scenario == "corpse":
            scenarios.test_use_quest_item_on_corpse(
                world, settings, query, eventually, db, gm, saveall, local=decide
            )
        elif scenario == "proximity":
            scenarios.test_use_quest_item_near_live_enemy(
                world, settings, query, eventually, db, saveall, local=decide
            )
        else:
            scenarios.test_use_targeted_quest_item_on_live_creature(
                world, query, eventually, saveall, taming_start, local=decide
            )
    except NoChoice:
        print("OUTCOME", scenario, method, "abstain", flush=True)
        return
    print("OUTCOME", scenario, method, "server reward confirmed", flush=True)


@pytest.mark.parametrize("method", ["ranker", "extractor", "regex"])
@pytest.mark.parametrize("scenario", ["recipient", "kill", "find"])
def test_local_binding(world, query, eventually, db, saveall, policies, method, scenario):
    from wowswarm.client.factions import combat_target_blocker
    from wowswarm.player import PlayerAPI

    # The evaluator fixes the quest and the start of a one-decision trial.
    # Only visible names, life state, quest text and phase enter select().
    ready = scenario != "kill"
    if scenario == "find":
        # Exploratory case chosen after scoring because "Find ..." has no
        # recipient preposition. Keep it separate from the original five.
        race, map_id, start, giver, title, end = (
            "night_elf",
            1,
            (6431.5, 384.2, 23.42),
            "Sentinel Elissa Starbreeze",
            "The Tower of Althalaxx",
            (7246.63, -658.96, 34.63),
        )
    elif ready:
        race, map_id, start, giver, title, end = (
            "undead",
            0,
            (1680.5, 1667.86, 135.855),
            "Undertaker Mordo",
            "Rude Awakening",
            (1843.32, 1639.9, 97.8113),
        )
    else:
        race, map_id, start, giver, title, end = (
            "orc",
            1,
            (-600.13, -4186.19, 41.27),
            "Gornek",
            "Cutting Teeth",
            (-449.98, -4314.05, 45.82),
        )

    def prepare(name):
        scenarios.seed_character(
            name,
            db=db,
            eventually=eventually,
            level=20 if scenario == "find" else 4,
            map_id=map_id,
            start=start,
        )

    async def trial(new_client):
        c = await new_client(race=race, class_="warrior", before_login=prepare)
        player = PlayerAPI(c)
        npc = await scenarios.visible_unit(player, name=giver)
        q = await scenarios.accept_quest_by_title(player, int(npc["guid"], 16), title)
        c = await scenarios.reconnect_at(
            new_client,
            c,
            name=c.character.name,
            account=c.account,
            password=c.password,
            race=race,
            class_="warrior",
            map_id=map_id,
            destination=end,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(c)
        info = await player.quest_info(q)
        assert info["result"] == "read"
        await asyncio.sleep(1)
        units = {}
        for u in sorted(player.snapshot(radius=None)["nearby"], key=lambda u: u["distance"]):
            if (
                u.get("name")
                and u["type"] == "creature"
                and u.get("alive")
                and (ready or (not combat_target_blocker(u) and u.get("claim") != "other"))
            ):
                units.setdefault(u["name"], u)
        candidates = [action("turn_in" if ready else "fight", n) for n in units]
        assert candidates
        choice = await asyncio.to_thread(select, policies, method, info, ready, candidates)
        unit = list(units.values())[choice]
        guid = int(unit["guid"], 16)
        if ready:
            if unit["distance"] > 4:
                await player.move_to(*scenarios.position(unit))
            await scenarios.finish_quest(player, guid, q)
            saved = await scenarios.saved_quest(query, eventually, saveall, c.guid, q)
            print("OUTCOME", scenario, method, saved, flush=True)
        else:
            assert not c.quest_log[q]["counts"][0]
            for _ in range(16):
                target = next(
                    (
                        u
                        for u in player.snapshot(radius=None)["nearby"]
                        if u["guid"] == unit["guid"]
                    ),
                    None,
                )
                if not target or not target.get("alive"):
                    break
                if target["distance"] > 3:
                    await player.move_to(*scenarios.position(target))
                await player.face(guid)
                await player.attack(guid)
                await asyncio.sleep(1)
            saved = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT mob_count1 FROM character_queststatus WHERE guid=%s AND quest=%s",
                c.guid,
                q,
                before=saveall,
                check=lambda rows: rows and rows[0]["mob_count1"] > 0,
            )
            print("OUTCOME", scenario, method, saved, flush=True)

    try:
        world(trial)
    except NoChoice:
        print("OUTCOME", scenario, method, "abstain", flush=True)
