"""Collect client-visible profiles on disposable characters for the rotation experiment."""

import asyncio
import json
import os
import time
from collections import Counter
from pathlib import Path

import pytest
from live_gear import deliver_kit
from rotation_series import FIELD_MAP, SITES, maximum_power, pull_count, run_series

from wowswarm.client.factions import combat_target_blocker
from wowswarm.evaluation.encounter_script import EncounterScript
from wowswarm.evaluation.rotation_trial import AREA, SELF, abilities, available, probe
from wowswarm.evaluation.supplies import counts
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

# Selected trainer ranks for level 40. No talent spells are inserted manually.
MAGE = [
    1461,
    8408,
    8402,
    8413,
    12825,
    8417,
    6131,
    8439,
    8423,
    8427,
    8495,
    1953,
    12051,
    8446,
    2139,
    8492,
    7320,
    6117,
]
PRIEST = [2791, 2767, 6060, 6066, 9592, 6078, 8106, 1006, 8124, 6064, 988, 9474, 15264, 2060]
WARRIOR = [11549, 11572, 6178, 8205, 11565, 7372, 2687, 1671, 7887, 11554, 11608, 8380, 20660, 8820]
# Talent IDs and point counts in a valid purchase order.
PROFILES = {
    "Fire": (
        "mage",
        MAGE,
        [(26, 5), (30, 5), (34, 5), (27, 3), (29, 1), (25, 3), (33, 3), (35, 5), (36, 1)],
    ),
    "Frost": (
        "mage",
        MAGE,
        [(37, 5), (73, 5), (38, 3), (62, 2), (61, 3), (69, 1), (67, 5), (72, 1), (68, 5), (71, 1)],
    ),
    "Shadow": (
        "priest",
        PRIEST,
        [
            (465, 5),
            (463, 5),
            (482, 2),
            (481, 5),
            (501, 1),
            (881, 3),
            (461, 5),
            (484, 1),
            (462, 3),
            (521, 1),
        ],
    ),
    "Arms": (
        "warrior",
        WARRIOR,
        [
            (124, 3),
            (130, 5),
            (127, 3),
            (126, 2),
            (641, 5),
            (131, 2),
            (121, 3),
            (662, 2),
            (133, 1),
            (123, 4),
            (135, 1),
        ],
    ),
}


@pytest.mark.parametrize("tree", PROFILES)
def test_rotation_profile(tree, world, db, eventually, query, gm, temp_account, settings):
    series = os.environ.get("WOWSWARM_ROTATION_SERIES")
    mixed = os.environ.get("WOWSWARM_MIXED_HISTORY") == "1"
    if mixed:
        from mixed_history import START, errands

        assert series == "cycle" and tree == "Shadow"
    cycle = series in {"cycle", "combat_only"}
    if series:
        assert series in {"original", "cycle", "combat_only"}
        assert settings.host == "127.0.0.2" and os.environ.get("WOWSWARM_PHASE2_AUDIT") == "1"
        assert os.environ.get("WOWSWARM_ROTATION_SCRIPTS")
    scripts = os.environ.get("WOWSWARM_ROTATION_SCRIPTS")
    equipped = os.environ.get("WOWSWARM_ROTATION_EQUIPPED") == "1"
    if series:
        assert equipped
    gear = ((4, 1715), (6, 4081), (15, 7943)) if tree == "Arms" else ((4, 10762), (6, 4046))
    if scripts:
        source = (Path(scripts) / f"{tree}.candidate.txt").read_text()
        if series:
            pos = dict(zip(("x", "y", "z"), START if mixed else SITES[tree], strict=True))
        else:
            # Distinct Highland Striders on the isolated realm. Setup only.
            groups = (
                (11337, 11338, 11341, 11361),
                (11370, 11387, 11445, 11460),
                (11461, 11462, 11468, 11486),
                (11506, 11523, 11526, 11546),
            )
            if equipped:
                groups = (
                    (11551, 11614, 11619, 11623),
                    (11629, 11633, 11639, 11460),
                    (11655, 11664, 11689, 11486),
                    (11732, 11827, 11938, 11963),
                )
            spawn = groups[int(os.environ.get("WOWSWARM_ROTATION_GROUP", 0))]
            index = list(PROFILES).index(tree)
            pos = query(
                "mangos",
                "SELECT position_x x,position_y y,position_z z FROM creature "
                "WHERE id=2559 AND map=0 AND guid=%s",
                spawn[index],
            )[0]
    class_, spells, build = PROFILES[tree]

    def prepare(name):
        guid = eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)[0][
            "guid"
        ]
        with db("characters").cursor() as cur:
            cur.execute("UPDATE characters SET level=40 WHERE guid=%s", (guid,))
            if scripts:
                cur.execute(
                    "UPDATE characters SET health=65535,power1=65535,map=%s,"
                    "position_x=%s,position_y=%s,position_z=%s WHERE guid=%s",
                    (
                        FIELD_MAP if series else 0,
                        pos["x"] + (19 if equipped and not series else 0),
                        pos["y"],
                        pos["z"],
                        guid,
                    ),
                )
                if equipped:
                    cur.execute(
                        "INSERT INTO character_skills (guid,skill,value,max) "
                        "VALUES (%s,95,200,200) ON DUPLICATE KEY UPDATE value=200,max=200",
                        (guid,),
                    )
                    for slot, _ in gear:
                        cur.execute(
                            "UPDATE character_inventory SET slot=%s "
                            "WHERE guid=%s AND bag=0 AND slot=%s",
                            (slot + 23, guid, slot),
                        )
                if tree == "Arms":
                    cur.execute(
                        "INSERT INTO character_skills (guid,skill,value,max) "
                        "VALUES (%s,43,200,200) ON DUPLICATE KEY UPDATE value=200,max=200",
                        (guid,),
                    )
            cur.executemany(
                "INSERT INTO character_spell (guid,spell) VALUES (%s,%s) "
                "ON DUPLICATE KEY UPDATE active=1,disabled=0",
                [(guid, spell) for spell in spells],
            )

        if scripts and equipped:
            deliver_kit(guid=guid, name=name, gm=gm, db=db, eventually=eventually, gear=gear)

            if series:
                for i in range(2):
                    kit = [(30 + i, 3927)]
                    if tree != "Arms":
                        kit.append((32 + i, 1645))
                    deliver_kit(guid=guid, name=name, gm=gm, db=db, eventually=eventually, gear=kit)
                if tree != "Arms":
                    deliver_kit(
                        guid=guid, name=name, gm=gm, db=db, eventually=eventually, gear=[(34, 1645)]
                    )

    async def run(new_client):
        client = await new_client(class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        assert await client.wait_until(
            lambda: player.snapshot()["talent_points"]["available_points"] == 31
        )
        for talent, points in build:
            for _ in range(points):
                receipt = await player.learn_talent(talent)
                assert receipt["result"] == "learned", receipt
        talents = player.talents()
        book = player.spellbook()
        assert player.snapshot()["character"]["level"] == 40
        assert talents["spent_points"] == 31
        assert set(spells) <= {s["id"] for s in book}
        tab = next(t for t in talents["tabs"] if t["name"] == tree)
        assert sum(t["current_rank"] for t in tab["talents"]) == 31
        profile = dict(
            level=player.snapshot()["character"]["level"], talents=talents, spellbook=book
        )
        if scripts:
            if equipped:
                assert set(gear) <= {
                    (it["slot"], it["entry"]) for it in player.snapshot()["equipment"] if it
                }
            # This fixture also replays historical controls. New code is type-checked
            # at authoring, and the full program always runs the mechanical probes here.
            assert not probe(profile, source, cycle=cycle)["errors"]
            if series:
                if mixed:
                    folder = Path(os.environ["WOWSWARM_ROTATION_RESULTS"])
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "profile.json").write_text(json.dumps(profile))
                    await errands(
                        client, player, tree, Path(scripts), folder / "town.json", SITES[tree]
                    )
                account = temp_account()
                gm.execute(f"account set gmlevel {account} 4")
                # World login reads access once. Wait for the asynchronous account
                # update before connecting this disposable referee.
                await asyncio.to_thread(
                    eventually,
                    "realmd",
                    "SELECT a.id FROM account a JOIN account_access aa ON aa.id=a.id "
                    "WHERE a.username=%s AND aa.gmlevel=4",
                    account,
                )

                def place_referee(name):
                    referee = eventually(
                        "characters", "SELECT guid FROM characters WHERE name=%s", name
                    )[0]
                    query(
                        "characters",
                        "UPDATE characters SET map=%s, position_x=%s, position_y=%s, "
                        "position_z=%s WHERE guid=%s",
                        FIELD_MAP,
                        *SITES[tree],
                        referee["guid"],
                    )

                admin = await new_client(
                    account=account, before_login=place_referee if FIELD_MAP else None
                )
                await admin.say(".gm on")
                await admin.say(".gm visible off")
                assert await admin.wait_until(
                    lambda: any(
                        e.get("chat_type") == "system"
                        and e.get("message", "").startswith("You are now invisible")
                        for e in admin.journal.query(("chat",))
                    ),
                    timeout=5,
                ), "referee access did not take effect"
                path = Path(os.environ["WOWSWARM_ROTATION_RESULTS"]) / f"{tree}.{series}.json"
                script = EncounterScript(source, rotation=not cycle, cycle=cycle)
                await run_series(client, player, admin, tree, script, series, path, fight)
                return
            result = await fight(client, player, tree, EncounterScript(source, rotation=True))
            kind = "equipped" if equipped else "combat"
            (Path(scripts) / f"{tree}.{kind}.json").write_text(json.dumps(result, indent=2))
            assert result["damage"] or result["effects"], result["trace"][:6]
        elif folder := os.environ.get("WOWSWARM_ROTATION_DIR"):
            dest = Path(folder)
            dest.mkdir(exist_ok=True, parents=True)
            (dest / f"{tree}.json").write_text(json.dumps(profile, indent=2))

    world(run, timeout=90 + 210 * pull_count() if series else 120)


async def fight(client, player, tree, rotation, *, expected=None, entry=2559):
    def candidates():
        return [
            u
            for u in player.snapshot(radius=55)["nearby"]
            if u.get("entry") == entry
            and u.get("alive")
            and not combat_target_blocker(u)
            and (expected is None or int(u["guid"], 16) == expected)
        ]

    assert await client.wait_until(lambda: bool(candidates()), timeout=6)
    unit = min(candidates(), key=lambda u: u["distance"])
    level = unit["level"]
    target = unit["guid"]
    guid = int(target, 16)
    await player.target(guid)
    trace = []
    effects = []
    start = time.monotonic()
    # Longer supplemental series can distinguish slow kills from deaths.
    seconds = (
        int(os.environ.get("WOWSWARM_ROTATION_COMBAT_SECONDS", 48)) if expected is not None else 48
    )
    assert 0 < seconds <= 120
    allow_stuns = expected is not None and os.environ.get("WOWSWARM_ROTATION_ALLOW_STUNS") == "1"
    deadline = start + seconds
    dead = False
    me = player.snapshot()["character"]
    while time.monotonic() < deadline:
        snap = player.snapshot(radius=65)
        me = snap["character"]
        unit = next((u for u in snap["nearby"] if u["guid"] == target), None)
        if not me["alive"]:
            break
        # Allow the same target to reappear while a projectile is in flight.
        if (
            not unit
            and expected is not None
            and await client.wait_until(
                lambda: any(u["guid"] == target for u in player.snapshot(radius=65)["nearby"]),
                timeout=4,
            )
        ):
            continue
        if not unit:
            break
        if not unit["alive"]:
            dead = True
            break
        if snap["active_cast"] or snap["channel"]:
            await asyncio.sleep(0.2)
            continue
        if unit["distance"] > 28:
            pos = unit["position"]
            await player.move_to(pos["x"], pos["y"], pos["z"], max_yards=unit["distance"] - 18)
            await asyncio.sleep(0.25)
            continue
        await player.face(guid)
        book = abilities(snap["spellbook"])
        inventory = Counter()
        for item in snap["inventory"]:
            inventory[str(item["entry"])] += item["count"]
        state = dict(
            **counts(inventory),
            max_power=maximum_power(client, tree),
            hp=me["health"] / me["max_health"],
            enemy_hp=unit["health"] / unit["max_health"],
            distance=unit["distance"],
            combat=me["in_combat"],
            casting=bool(unit.get("casting")),
            power=me["rage"] / 10 if tree == "Arms" else me["mana"],
            enemies=max(1, sum(u.get("target") == me["guid"] for u in snap["nearby"])),
            buffs={a["name"] for a in me["auras"]},
            debuffs={a["name"] for a in player.auras(guid)},
        )
        state["ready"] = available(book, state, live=True)
        cmd = rotation.decide(state)
        row = dict(
            at=round(time.monotonic() - start, 2),
            command=cmd,
            distance=unit["distance"],
            hp=me["health"],
            target_hp=unit["health"],
            enemy_hp=state["enemy_hp"],
            combat=state["combat"],
            casting=state["casting"],
            enemies=state["enemies"],
            power=state["power"],
            ready=sorted(state["ready"]),
            buffs=sorted(state["buffs"]),
            debuffs=sorted(state["debuffs"]),
        )
        trace.append(row)
        if cmd == "wait":
            await asyncio.sleep(0.4)
            continue
        if cmd == "basic":
            if unit["distance"] > 4:
                pos = unit["position"]
                await player.move_to(pos["x"], pos["y"], pos["z"], max_yards=unit["distance"] - 3)
                await player.face(guid)
            row["receipt"] = await player.attack(guid)
            await asyncio.sleep(0.6)
            continue
        if cmd in ("Cleave", "Heroic Strike", "Slam") and client.attacking != guid:
            # Queued weapon specials require a swing timer.
            row["swing"] = await player.attack(guid)
        spell = book[cmd]
        row["rank"] = spell["rank"]
        receiver = None if cmd in AREA | SELF else guid
        sent = time.time()
        row["receipt"] = await player.cast(spell["id"], receiver)
        await asyncio.sleep(0.35)
        # Charge moves the player on a server spline. Wait for its observed
        # destination before starting a second approach from the old position.
        if cmd == "Charge" and row["receipt"]["result"] == "launched":
            spline = client.me.spline
            if spline and spline.started_at >= sent:
                await asyncio.sleep(max(0, spline.started_at + spline.duration_s - time.time()))
                client.position = spline.end
                row["server_move"] = spline.duration_s
        if any(a["spell"] == spell["id"] for a in player.auras(receiver)):
            effects.append(cmd)
        if len(trace) >= 4 and all(
            t["command"] == cmd
            and t.get("receipt", {}).get("result") == "failed"
            and not (allow_stuns and t["receipt"].get("reason") == "stunned")
            for t in trace[-4:]
        ):
            break
        if len(trace) >= 6 and all(t["command"] == cmd for t in trace[-6:]) and not me["in_combat"]:
            break
    damage = [
        dict(spell=h["spell"], damage=h["damage"])
        for h in player.events(("spell_damage",))
        if h["attacker"] == me["guid"] and h["target"] == target and h["damage"] > 0
    ]
    return dict(
        level=level,
        trace=trace,
        damage=damage,
        effects=effects,
        dead=dead,
        alive=me["alive"],
        limit_seconds=seconds,
        allow_stuns=allow_stuns,
    )
