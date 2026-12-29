"""Opt-in matched graphical and headless client experiments on a private realm."""

import asyncio
import json
import math
import os
import secrets
import subprocess
from pathlib import Path

import pytest

from wowswarm.evaluation import client_traffic as traffic
from wowswarm.evaluation.quest_baseline import _visible_reward_npcs
from wowswarm.player import PlayerAPI
from wowswarm.runtime.context import PlannerContext, StateInspection

pytestmark = [
    pytest.mark.server,
    pytest.mark.long_scenario,
    pytest.mark.skipif(
        not os.getenv("WOWSWARM_PARITY_CLIENT"), reason="requires a dedicated graphical test client"
    ),
]

STAGE = (1678.99, 1667.86, 135.85)
HIDDEN = (1824.01, 1638.53, 95.62)
CLEAR = (1843.32, 1639.9, 97.8113)
ROAD = (-8985.33, -149.461, 82.0318)


def windows_path(path):
    return subprocess.check_output(["wslpath", "-w", str(path)], text=True).strip()


async def check_chapel(subject, visible):
    player = PlayerAPI(subject)
    snapshot = player.snapshot(radius=None)
    [npc] = [o for o in subject.objects.wire_objects() if o.entry == 1569]
    name = "Shadow Priest Sarvis"
    assert (name in _visible_reward_npcs(snapshot)) == visible
    if visible:
        assert subject.observe(npc.guid)["quest_marker"] == "yellow_question_mark"
        return
    dot = {
        "name": name,
        "bearing": "N",
        "approx_yards": 20,
        "approx_vertical_yards": round((npc.current_position().z - subject.position.z) / 5) * 5,
    }
    assert dot in snapshot["minimap_turn_ins"]
    context = PlannerContext(player, None, lambda _: 0)
    for section in ("nearby", "minimap_turn_ins"):
        answer = await context.answer_inspection(snapshot, StateInspection(section, name))
        assert list(answer.rows) == ([dot] if section == "minimap_turn_ins" else [])
    assert subject.observe(npc.guid) is None
    assert npc.guid not in subject.questgiver_statuses
    assert (await subject.target(npc.guid))["reason"] == "not_visible"
    assert (await subject.talk_to(npc.guid))["reason"] == "not_visible"
    assert (await subject.quest_status(npc.guid))["reason"] == "not_visible"


@pytest.mark.parametrize("scenario", ["movement", "sarvis"])
def test_compare(world, temp_account, gm, query, eventually, settings, scenario):
    container = os.environ["WOWSWARM_PARITY_CONTAINER"]
    client = Path(os.environ["WOWSWARM_PARITY_CLIENT"])
    assert settings.host == "127.0.0.2" and "isolated" in container
    assert (client / "realmlist.wtf").read_text().strip() == "set realmlist 127.0.0.2"

    def docker(*args):
        return subprocess.check_output(["docker", "exec", "--user", "vmangos", container, *args])

    docker("test", "-w", "/home/vmangos")
    start = (-9140.0, -135.0, 76.11) if scenario == "movement" else STAGE
    pwd = secrets.token_hex(7)
    obs = temp_account(pwd)
    gm.execute(f"account set gmlevel {obs} 6")

    def prepare(name):
        guid = eventually(
            "characters", "SELECT guid FROM characters WHERE name=%s AND online=0", name
        )[0]["guid"]
        reset(name)
        if scenario == "sarvis":
            query(
                "characters",
                "INSERT INTO character_queststatus (guid,quest,status) VALUES (%s,363,1)",
                guid,
            )

    def reset(name):
        query(
            "characters",
            "UPDATE characters SET position_x=%s,position_y=%s,position_z=%s,orientation=0,map=0 "
            "WHERE name=%s AND online=0",
            *start,
            name,
        )

    async def run(new_client):
        subject = await new_client(
            race="human" if scenario == "movement" else "undead",
            class_="warrior",
            before_login=prepare,
        )
        admin = await new_client(race="undead", class_="warrior", account=obs, password=pwd)
        name, account, guid = subject.character.name, subject.account, subject.guid

        async def cmd(s, wait=0.6):
            await admin.say("." + s)
            await asyncio.sleep(wait)

        async def select():
            assert await admin.wait_until(lambda: admin.objects.get(guid), 8)
            assert (await admin.target(guid))["result"] == "sent"
            await asyncio.sleep(0.4)

        async def go(p):
            await cmd("go xyzo " + " ".join(map(str, p)) + " 0 0")
            assert await admin.wait_until(
                lambda: math.dist(p, (admin.position.x, admin.position.y, admin.position.z)) < 1, 5
            )

        await cmd("gm visible off")
        await cmd("gm on")
        await go(start)

        def online(value):
            eventually(
                "characters",
                "SELECT online FROM characters WHERE name=%s",
                name,
                timeout=55,
                check=lambda rows: bool(rows) and rows[0]["online"] == value,
            )

        def files():
            return [
                f
                for f in docker("ls", "/home/vmangos").decode().splitlines()
                if f.startswith("packet_log_" + account + "_") and f.endswith(".pkt")
            ]

        async def trace(native):
            await select()
            assert not files()
            try:
                await cmd("sniff on")
                assert len(files()) == 1
                if scenario == "movement":
                    await go(ROAD)
                    await cmd("namego " + name, 3)
                if scenario == "sarvis":
                    for p in (HIDDEN, CLEAR, HIDDEN):
                        await go(p)
                        await cmd("namego " + name, 3)
                        if not native:
                            await check_chapel(subject, p == CLEAR)
                elif native:
                    proc.stdin.write(b"route\n")
                    proc.stdin.flush()
                    assert (
                        await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 25)
                    ).strip() == b"done"
                else:
                    for leg in traffic.runs(graphical):
                        result = await subject.move_to(*leg["stop"])
                        assert result["result"] == "arrived", result
                        await asyncio.sleep(0.45)
                        if "turn" in leg:
                            await subject.turn(leg["turn"])
                            await asyncio.sleep(0.95)
                await select()
                await cmd("sniff off")
                path = "/home/vmangos/" + files()[0]
                return docker("cat", path)
            finally:
                for f in files():
                    docker("rm", "/home/vmangos/" + f)

        await subject.close()
        await asyncio.to_thread(online, 0)
        proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                windows_path(Path(__file__).with_name("parity-client.ps1")),
                "-Client",
                windows_path(client),
                "-Account",
                account,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            await asyncio.to_thread(online, 1)
            await asyncio.sleep(4)
            graphical = await trace(True)
        finally:
            proc.stdin.close()
            await asyncio.to_thread(proc.wait, timeout=15)
            await asyncio.to_thread(online, 0)
        if scenario == "movement":
            assert len(traffic.runs(graphical)) == 3
        await go(start)
        subject = await new_client(name, account=account, reconnect=True, before_login=reset)
        await asyncio.sleep(3)
        headless = await trace(False)
        if scenario == "movement":
            report = traffic.compare_movement(headless, graphical)
            assert report["max_start_xy_error_yd"] < 0.25
            assert report["max_stop_error_yd"] < 0.5
            left, right = report["headless"], report["native"]
            assert left["unique_givers"] == right["unique_givers"]
            assert sorted(left["statuses"]) == sorted(right["statuses"])
            for phase in ("before", "during"):
                assert sorted(left["queried_entries"][phase]) == sorted(
                    right["queried_entries"][phase]
                )
            entries = set(report["native"]["queried_entries"]["before"])
            report["headless_visibility"] = [
                [e["kind"], e["entry"]]
                for e in subject.journal.query(["appeared", "disappeared"])
                if e.get("entry") in entries
            ]
        else:
            report = traffic.compare(headless, graphical, 1569)
            assert len(report["native"]["phases"]) == 3
            assert "reward2" in report["native"]["phases"][0]["target_status"]
            for key in ("status_queries", "target_status"):
                assert [p[key] for p in report["headless"]["phases"]] == [
                    p[key] for p in report["native"]["phases"]
                ]
        print(json.dumps(report))
        if dest := os.getenv("WOWSWARM_PARITY_REPORT"):
            Path(dest, scenario + ".json").write_text(json.dumps(report, indent=2))

    world(run, timeout=190)
