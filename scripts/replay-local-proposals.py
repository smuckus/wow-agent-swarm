"""Replay retained decisions offline. Requires the player's road data and MiniLM checkpoint.

The transition journal is a lossy snapshot. Do not substitute today's quest log,
contacts or the character's final model for missing historical information.
"""

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.outcome_policy import PredictivePolicy
from wowswarm.evaluation.quest_baseline import (
    DIALOG_OPTION_SKILL,
    MAP_SEARCH_SPEC,
    SCENARIO_SKILLS,
    SKILL_SPECS,
    VENDOR_SKILLS,
    ScenarioSkills,
    _observed_skill_inputs,
)
from wowswarm.evaluation.quest_ranker import load
from wowswarm.evaluation.survival import SurvivalPolicy
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.roads import DEFAULT_ROAD_SNAP, RoadBook
from wowswarm.runtime.prediction import WINDOWS, Example, OutcomeModel, binding_key
from wowswarm.runtime.skill_effects import STARTER_EFFECTS
from wowswarm.terrain_water import TerrainWater

EXTRA = (*VENDOR_SKILLS, DIALOG_OPTION_SKILL, "open_trainer", "train")
SPECS = {
    **SKILL_SPECS,
    **{name: SCENARIO_SKILLS[name] for name in EXTRA},
    "explore_for": MAP_SEARCH_SPEC,
}


def snapshots(db, roads):
    # Latest grounded observation, plus the latest near a usable road if different.
    first = True
    for i, stamp, before, action in db.execute("""SELECT id,stamp,before,action
        FROM transitions WHERE parent IS NULL AND action LIKE 'skill:%' ORDER BY id DESC"""):
        state = json.loads(before)
        c = state["character"]
        if not c.get("position") or not c.get("alive") or c.get("in_combat"):
            continue
        p = c["position"]
        local = roads.nearby(c["map_id"], p["x"], p["y"])
        on_road = local.get("nearest") and local["distance"] <= DEFAULT_ROAD_SNAP
        if first or on_road:
            state["roads"] = local
            yield i, stamp, state, action, first
            first = False
        if on_road:
            break


def memory(db, stamp):
    model = OutcomeModel()
    # Source IDs survive retirement of detailed records. Use an older, dated
    # record as a conservative watermark, even for the rows without a timestamp.
    for sample, args in db.execute(
        """SELECT t.sample,r.args FROM training t
         LEFT JOIN transition_records r ON t.source=r.id AND r.action=t.action
         WHERE t.source <= (SELECT max(id) FROM transition_records WHERE stamp < ?)
         ORDER BY t.seq""",
        (stamp - max(WINDOWS),),
    ):
        row = json.loads(sample)
        if args and row["action"].startswith("skill:"):
            row["binding"] = binding_key(json.loads(args))
        model.learn(Example.from_record(row))
    return model


def observations(path, stamp, state, travel):
    log = {int(q): v for q, v in state["quest_log"].items()}
    state.update(
        quest_log=log,
        quests={},
        travel={},
        professions=[],
        recipes=[],
        tracked_resources={},
        tracked_nodes=[],
    )
    for k in ("places", "connections"):
        state["travel"][k] = [
            row
            for row in travel[k]
            if row.get("evidence") and all(e["observed_at"] <= stamp for e in row["evidence"])
        ]
    units = {u["guid"]: u for u in state["nearby"]}
    with path.open("rb") as events:
        for line in events:
            if b'"kind": "quest_info"' not in line and b'"kind": "appeared"' not in line:
                continue
            if not line.endswith(b"\n"):
                continue
            event = json.loads(line)
            if event["t"] > stamp:
                break
            if event["kind"] == "quest_info" and event["quest_id"] in log:
                state["quests"][event["quest_id"]] = event
            if (u := units.get(event.get("guid"))) and event["kind"] == "appeared":
                for key in ("entry", "npc_flags", "is_vendor", "is_trainer", "can_repair"):
                    if key in event:
                        u[key] = event[key]


async def replay(root, roads, score, threshold, nav, water):
    travel = json.loads((root / "travel.json").read_text())
    with closing(
        sqlite3.connect((root / "transitions.sqlite").as_uri() + "?mode=ro", uri=True)
    ) as db:
        for i, stamp, state, previous, latest in list(snapshots(db, roads)):
            observations(root / "client.jsonl", stamp, state, travel)
            planner = LocalQuestPlanner(sustained=True)
            # Live decisions advance the rotating proposal window. Use the
            # ID of this foreground dispatch to avoid repeating page zero.
            planner.proposals.cursor = i
            model = memory(db, stamp)
            policy = SurvivalPolicy(None, None, None)
            policy.predictions = PredictivePolicy(SimpleNamespace(db=db, model=model), "active")
            selectors = _observed_skill_inputs(state, {})
            selectors.update(ScenarioSkills({}, None, EXTRA, None).observed_inputs(state))
            if not await planner.prepare(state, {}, score, threshold):
                await planner.prepare(state, {}, score, threshold)
            # Only counts survived compression. Restore them for the estimator
            # after binding, without creating any executable spells or items.
            inputs = json.loads(
                db.execute("SELECT inputs FROM transitions WHERE id=?", (i,)).fetchone()[0] or "{}"
            )
            state["spellbook"] = [{}] * inputs.get("abilities", 0)
            state["consumables"] = [{}] * inputs.get("consumables", 0)
            c = state["character"]
            player = PlayerAPI(
                SimpleNamespace(
                    map_id=c["map_id"],
                    position=SimpleNamespace(**c["position"]),
                    navigator=nav,
                    terrain_water=water,
                    ghost=False,
                )
            )
            for _ in range(6):
                chosen, options = planner.choose(
                    state,
                    [],
                    selectors,
                    lambda n: STARTER_EFFECTS.get(n, ()),
                    model,
                    specs=SPECS,
                    assess_pull=policy.assess_pull,
                    assess_route=policy.assess_route,
                    require_routes=True,
                )
                if not planner.paths.pending and not planner.probe_request:
                    break
                await planner.preview_moves(player)
            else:
                raise RuntimeError("route preview failed to settle")
            print(
                json.dumps(
                    dict(
                        name=root.name,
                        id=i,
                        stamp=stamp,
                        latest=latest,
                        where=c.get("location"),
                        road_distance=state["roads"].get("distance"),
                        destinations=selectors["travel_to_known_place"][1],
                        original=previous,
                        proposals=planner.proposals.trace,
                        ranked=[o["steps"][0] for o in options],
                        scores=[o["score"] for o in options],
                        chosen=({"skill": chosen.skill, **chosen.inputs} if chosen else None),
                        declined=planner.adventure.context.get("declined_plan"),
                    )
                ),
                flush=True,
            )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("characters", nargs="+", type=Path)
    parser.add_argument("--navigation", default="http://127.0.0.1:8090")
    args = parser.parse_args()
    roads = RoadBook()
    if not roads.root:
        parser.error("set WOWSWARM_DATA_DIR to player data")
    score, threshold = load()
    nav = Navigator(args.navigation)
    water = TerrainWater(os.environ["WOWSWARM_DATA_DIR"])
    for path in args.characters:
        await replay(path.resolve(), roads, score, threshold, nav, water)


if __name__ == "__main__":
    asyncio.run(main())
