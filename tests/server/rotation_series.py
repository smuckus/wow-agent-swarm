"""Matched series on an isolated realm. Only the disposable referee can summon."""

import asyncio
import json
import math
import os
import time
from collections import Counter
from contextlib import asynccontextmanager
from unittest.mock import patch

from wowswarm.client.objects import F
from wowswarm.evaluation.rotation_trial import abilities, outside_ready
from wowswarm.evaluation.supplies import KIT, counts

# Outdoor locations in Elwynn away from natural Highland Strider spawns.
SITES = {
    "Fire": (-9185, -170, 67.57),
    "Frost": (-9410, 10, 60.37),
    "Shadow": (-9320, -50, 67.15),
    "Arms": (-8825, -365, 70.86),
}
FIELD = os.environ.get("WOWSWARM_ROTATION_FIELD", "A")
if FIELD in {"B", "D", "F"}:
    SITES = {
        "Fire": (-9645, -815, 44.04),
        "Frost": (-9570, -965, 48.45),
        "Shadow": (-9765, -425, 44.72),
        "Arms": (-9600, -140, 59.10),
    }
# Extra fields per build for concurrent comparisons at separated locations.
if FIELD in {"C", "D"}:
    SITES = {"Shadow": SITES["Fire"], "Frost": SITES["Arms"]}
elif FIELD in {"E", "F"}:
    SITES = {"Shadow": SITES["Arms"], "Frost": SITES["Fire"]}
# Outdoor map 0 fields for parallel Frost trials, separated by >=150 yards.
# Each has an 18-yard walkable pull with clear initial sight.
FROST_FIELDS = (
    (-9730, -1880, 49.67),
    (-9720, 660, 32.01),
    (-9840, 380, 37.86),
    (-9340, 20, 62.76),
    (-10020, 80, 33.92),
    (-9500, 200, 54.31),
    (-9640, -1340, 50.84),
    (-9280, -1260, 72.88),
    (-10075, -905, 35.71),
    (-9750, -420, 45.91),
    (-9110, -1100, 73.5),
    (-9110, -1260, 74.49),
    (-9670, -580, 51.52),
    (-9350, -780, 65.98),
    (-9540, 540, 50.49),
    (-10060, -660, 41.18),
    (-9790, -260, 41.46),
    (-9500, -720, 59.86),
    (-8830, -380, 73.44),
    (-9390, -540, 69.25),
    (-9670, 260, 46.66),
    (-9380, -1000, 64.51),
    (-9880, 600, 38.87),
    (-9820, -1300, 39.67),
    (-9430, 340, 54.7),
    (-9685, -1640, 59.74),
    (-9480, -1440, 58.93),
    (-9750, -980, 40.78),
    (-9750, -780, 42.61),
    (-9670, -20, 43.97),
    (-8920, -860, 71.88),
    (-9160, -820, 71.35),
)
# Flat, unpopulated corner of Azshara Crater on the isolated test realm.
FIELD_MAP = 37 if FIELD.startswith("flat-") else 0
if FIELD_MAP == 37:
    axis = (640, 800, 960, 1173, 1333, 1493)
    FROST_FIELDS = tuple((x, -y, -29.55) for x in axis for y in reversed(axis))
if FIELD.startswith(("lane-", "flat-")):
    lane = int(FIELD.split("-", 1)[1])
    if not 0 <= lane < len(FROST_FIELDS):
        raise ValueError("Invalid Frost trial field")
    SITES = {"Frost": FROST_FIELDS[lane]}
SUPPLIES = {entry: spec[0] for entry, spec in KIT.items()}


def maximum_power(client, tree):
    return 100 if tree == "Arms" else client.me.fields[F.UNIT_MAXPOWER1]


def resources(client, player, tree):
    snapshot = player.snapshot()
    me = snapshot["character"]
    counts = Counter()
    for item in snapshot["inventory"]:
        counts[str(item["entry"])] += item["count"]
    return dict(
        inventory_counts=dict(counts),
        money=me["money"],
        hp=me["health"],
        max_hp=me["max_health"],
        power=me["rage"] / 10 if tree == "Arms" else me["mana"],
        max_power=maximum_power(client, tree),
        buffs=[a["name"] for a in me["auras"]],
        alive=me["alive"],
    )


async def outside(client, player, tree, script, phase):
    start = time.monotonic()
    actions = []
    deadline = start + 40
    result = "deadline"
    while time.monotonic() < deadline:
        snap = player.snapshot()
        if not snap["character"]["alive"]:
            result = "death"
            break
        if snap["active_cast"] or snap["channel"]:
            await asyncio.sleep(0.2)
            continue
        supplies = {
            SUPPLIES[i["entry"]]: int(i["guid"], 16)
            for i in snap["inventory"]
            if i.get("entry") in SUPPLIES
        }
        book = abilities(snap["spellbook"])
        res = resources(client, player, tree)
        state = dict(
            **counts(res["inventory_counts"]),
            hp=res["hp"] / res["max_hp"],
            power=res["power"],
            max_power=res["max_power"],
            combat=snap["character"]["in_combat"],
            casting=False,
            distance=0,
            enemies=0,
            enemy_hp=0,
            buffs=set(res["buffs"]),
            debuffs=set(),
        )
        state["ready"] = outside_ready(book, state, supplies, live=True)
        cmd = script.decide(state, phase=phase)
        row = dict(
            command=cmd,
            before=res,
            combat=state["combat"],
            ready=sorted(state["ready"]),
            at=round(time.monotonic() - start, 2),
        )
        actions.append(row)
        if cmd == "done":
            result = "done"
            break
        if cmd == "wait":
            await asyncio.sleep(0.6)
            continue
        if cmd in supplies:
            receipt = await player.use_item(supplies[cmd])
            row["receipt"] = receipt
            if receipt["result"] in {"started", "launched"}:
                key = "hp" if cmd == "eat" else "power"

                def full(key=key):
                    now = resources(client, player, tree)
                    return now[key] >= now["max_" + key] or not now["alive"]

                await client.wait_until(
                    full, timeout=max(0.1, min(31, deadline - time.monotonic()))
                )
                await player.stand()
        else:
            row["receipt"] = await player.cast(book[cmd]["id"], None)
        await asyncio.sleep(0.5)
        if len(actions) >= 4 and all(
            a["command"] == cmd and a.get("receipt", {}).get("result") == "failed"
            for a in actions[-4:]
        ):
            result = "repeated failure"
            break
    return dict(
        status=result,
        seconds=round(time.monotonic() - start, 2),
        actions=actions,
        end=resources(client, player, tree),
    )


@asynccontextmanager
async def opponent(admin, client, player, tree, entry):
    pos = client.position
    yards = 3 if tree == "Arms" else 18
    if tree == "Frost":
        yards = int(os.environ.get("WOWSWARM_ROTATION_DISTANCE", yards))
        assert 5 <= yards <= 25
    direction = 1 if pos.x <= SITES[tree][0] + yards / 2 else -1
    point = await player.project_walkable(pos.x + direction * yards, pos.y, pos.z)
    assert point is not None
    assert client.map_id == FIELD_MAP
    async with summoned_opponent(admin, point, FIELD_MAP, entry) as guid:
        yield guid


@asynccontextmanager
async def summoned_opponent(admin, point, map_id, entry):
    await admin.say(".go xyzo " + " ".join(map(str, point)) + f" 0 {map_id}")
    assert await admin.wait_until(
        lambda: math.dist((admin.position.x, admin.position.y, admin.position.z), point) < 1, 5
    )
    await asyncio.sleep(0.4)

    def nearby():
        return {
            o.guid
            for o in admin.objects.objects.values()
            if o.kind == "creature" and o.entry == entry
        }

    existing = nearby()
    await admin.say(f".npc summon {entry}")
    assert await admin.wait_until(lambda: nearby() - existing, 5), "referee summon"
    (guid,) = nearby() - existing
    try:
        yield guid
    finally:
        # Selection and the chat command can be processed on separate ticks.
        for _ in range(3):
            if guid not in nearby():
                break
            assert (await admin.target(guid))["result"] == "sent"
            await asyncio.sleep(0.35)
            await admin.say(".npc despawn")
            if await admin.wait_until(lambda: guid not in nearby(), 2):
                break
        assert guid not in nearby(), "referee cleanup"


def pull_count():
    pulls = int(os.environ.get("WOWSWARM_ROTATION_PULLS", "3"))
    if not 1 <= pulls <= 12:
        raise ValueError("Expected 1 to 12 consecutive pulls")
    return pulls


async def run_series(client, player, admin, tree, script, series, path, fight):
    # Record every observed change, including gains and losses between decisions.
    # Keep the recorder on this disposable client and outside the skill state.
    update = client.objects.update_values
    mana = []

    def observe(guid, mask):
        obj, changed = update(guid, mask)
        if guid == client.guid and F.UNIT_POWER1 in changed and tree != "Arms":
            mana.append(changed[F.UNIT_POWER1])
        return obj, changed

    with patch.object(client.objects, "update_values", observe):
        await _run_series(client, player, admin, tree, script, series, path, fight, mana)


async def _run_series(client, player, admin, tree, script, series, path, fight, mana):
    entry = int(os.environ.get("WOWSWARM_ROTATION_ENEMY", "2559"))
    if entry not in {2559, 1150, 2248}:
        raise ValueError("Unknown rotation trial opponent")
    cycle = series == "cycle"
    path.parent.mkdir(parents=True, exist_ok=True)
    pulls = pull_count()
    report = dict(
        entry=entry,
        tree=tree,
        series=series,
        cycle=cycle,
        map_id=client.map_id,
        site=SITES[tree],
        pulls=pulls,
        rounds=[],
    )
    book = abilities(player.spellbook())
    evocation = book.get("Evocation")
    start = time.monotonic()

    def save():
        if tree != "Arms" and report["rounds"]:
            report["rounds"][-1]["mana_updates"].extend(mana)
            mana.clear()
        report["seconds"] = round(time.monotonic() - start, 2)
        path.write_text(json.dumps(report, indent=2))

    for number in range(1, pulls + 1):
        row = dict(number=number, start=resources(client, player, tree))
        if tree != "Arms":
            row["mana_updates"] = [row["start"]["power"]]
            mana.clear()
        report["rounds"].append(row)
        save()
        if cycle:
            row["prepare"] = await outside(client, player, tree, script, "prepare")
            save()
            if row["prepare"]["status"] != "done":
                break
        async with opponent(admin, client, player, tree, entry) as guid:
            row["pull"] = resources(client, player, tree)
            row["cooldowns_at_pull_ms"] = {
                name: client.cooldown(spell["id"], include_global=False)["remaining_ms"]
                for name, spell in book.items()
            }
            if evocation:
                row["evocation_at_pull"] = client.cooldown(evocation["id"], include_global=False)
            then = time.monotonic()
            result = await fight(client, player, tree, script, expected=guid, entry=entry)
            row["combat"] = dict(result, seconds=round(time.monotonic() - then, 2))
            # Any assistance from a local guard invalidates this series.
            row["external_hits"] = [
                e
                for e in player.events(("melee", "spell_damage"))
                if e.get("target") == f"0x{guid:016X}"
                and e.get("attacker") != f"0x{client.guid:016X}"
            ]
            row["end"] = resources(client, player, tree)
            save()
        if FIELD.startswith(("lane-", "flat-")):
            assert not row["external_hits"], "outside assistance"
            assert all(t["enemies"] == 1 for t in result["trace"]), "additional opponent"
        if not result["dead"] or not result["alive"] or number == pulls:
            break
        assert await client.wait_until(
            lambda: not player.snapshot()["character"]["in_combat"], timeout=10
        )
        if cycle:
            row["recover"] = await outside(client, player, tree, script, "recover")
            save()
            if row["recover"]["status"] != "done":
                break
    save()
    assert not any(r.get("external_hits") for r in report["rounds"])
    assert all(r["combat"]["trace"] for r in report["rounds"] if "combat" in r)
