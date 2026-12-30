"""CPU combat experiment on the isolated live realm. No controller sees the referee."""

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from rotation_series import summoned_opponent

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import ADAPTIVE_FIGHT_REVISION, QuestBaseline
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.player import PlayerAPI
from wowswarm.runtime.abilities import AbilityPolicy

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

# Disposable level 9 spellbooks. The same abilities are known in all arms.
BOOKS = {
    "mage": ("human", [143, 1459, 116, 205, 2136, 118]),
    "druid": ("night_elf", [5177, 8921, 774, 467, 1126, 339]),
    "warrior": ("human", [284, 6673, 772, 100, 6343, 3127]),
}
LANES = {"starter": -800, "fresh": -1333, "experienced": -1493, "scheduler": -640}
MAP = 37
TRAIN = 113
UNSEEN = 525


class Context:
    def __init__(self, player, guid):
        self.inputs = {"target": f"0x{guid:016X}"}
        self.player = player
        self.snapshot = player.snapshot
        self.calls = []

    async def action(self, name, *args, **kwargs):
        result = await getattr(self.player, name)(*args, **kwargs)
        if name in ("attack", "cast"):
            self.calls.append([name, args[0], result["result"], result.get("reason")])
        return result


@asynccontextmanager
async def matched_opponent(client, player, admin, entry, site):
    pos = client.position
    direction = 1 if pos.x <= site[0] + 8 else -1
    point = await player.project_walkable(pos.x + direction * 16, pos.y, pos.z)
    assert point and client.map_id == MAP
    for _ in range(20):
        async with summoned_opponent(admin, point, MAP, entry) as guid:
            assert await client.wait_until(lambda: guid in client.objects.objects, 5)
            unit = client.observe(guid)
            assert unit
            if unit["level"] == 6:
                yield guid, unit
                return
    pytest.fail("Could not match opponent level")


def stats(player):
    me = player.snapshot()["character"]
    return {
        k: me.get(k) for k in ("level", "health", "max_health", "mana", "max_mana", "rage", "alive")
    }


async def bout(client, player, admin, site, entry, skills, abilities, history=None):
    async with matched_opponent(client, player, admin, entry, site) as (guid, unit):
        ctx = Context(player, guid)
        snap = player.snapshot()
        start = stats(player)
        assert start["level"] == 9
        if history:
            history.start(str(guid), None, "skill:fight", "starter", ctx.inputs, snap)
        now = time.monotonic()
        result = await skills.fight(ctx, abilities=abilities)
        elapsed = time.monotonic() - now
        await asyncio.sleep(0.4)
        if history:
            history.end(str(guid), "skill_completed", result=result.status)
        end = stats(player)
        events = player.events(
            ("spell_launched", "spell_damage", "melee", "xp_gained", "spell_heal"),
            after=snap["event_sequence"],
        )
        owner = snap["character"]["guid"]
        target = ctx.inputs["target"]
        credit = [
            e
            for e in events
            if e["kind"] == "xp_gained" and e.get("target") == guid and e.get("exp_type") == "kill"
        ]
        external = [
            e
            for e in events
            if e.get("target") == target and e.get("attacker") not in (None, owner)
        ]
        assert not external, external
        assert not any(
            e.get("target") == owner and e.get("attacker") not in (None, target) for e in events
        )
        assert result.status != "done" or credit, (result, events[-4:])
        row = dict(
            decisions=abilities.last if abilities else [],
            entry=entry,
            target=guid,
            level=unit["level"],
            distance=unit["distance"],
            start=start,
            end=end,
            seconds=round(elapsed, 3),
            status=result.status,
            reason=result.reason,
            credit=credit,
            casts=[
                e["spell"]
                for e in events
                if e.get("caster") == owner and e["kind"] == "spell_launched"
            ],
            calls=ctx.calls,
        )
    recovery = time.monotonic()
    if end["alive"] and credit:

        def recovered():
            snapshot = player.snapshot()
            if history and history.commitment:
                history.follow(snapshot)
            me = snapshot["character"]
            return (
                not me["in_combat"]
                and me["health"] == me["max_health"]
                and me.get("mana", 0) == me.get("max_mana", 0)
            )

        assert await client.wait_until(recovered, timeout=100), stats(player)
    if history:
        history.follow(player.snapshot())
    row["recovery"] = round(time.monotonic() - recovery, 3)
    return row


async def setup_lane(
    new_client, class_, site, db, eventually, query, temp_account, gm, load_items=None
):
    race, spells = BOOKS[class_]

    def prepare(name):
        guid = eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)[0][
            "guid"
        ]
        with db("characters").cursor() as cur:
            cur.execute(
                "UPDATE characters SET level=9,health=65535,power1=65535,"
                "map=%s,position_x=%s,position_y=%s,position_z=%s WHERE guid=%s",
                (MAP, *site, guid),
            )
            cur.executemany(
                "INSERT INTO character_spell (guid,spell) VALUES (%s,%s) "
                "ON DUPLICATE KEY UPDATE active=1,disabled=0",
                [(guid, s) for s in spells],
            )
            cur.executemany(
                "INSERT INTO character_skills (guid,skill,value,max) VALUES (%s,%s,45,45) "
                "ON DUPLICATE KEY UPDATE value=45,max=45",
                [(guid, s) for s in (95, 43 if class_ == "warrior" else 136)],
            )

        if load_items:
            load_items(name, guid)

    client = await new_client(race=race, class_=class_, before_login=prepare)
    player = PlayerAPI(client)
    assert set(spells) <= set(client.spells)
    account = temp_account()
    gm.execute(f"account set gmlevel {account} 4")
    await asyncio.to_thread(
        eventually,
        "realmd",
        "SELECT a.id FROM account a JOIN account_access aa ON aa.id=a.id "
        "WHERE a.username=%s AND aa.gmlevel=4",
        account,
    )

    def place(name):
        query(
            "characters",
            "UPDATE characters SET map=%s,position_x=%s,position_y=%s,position_z=%s WHERE name=%s",
            MAP,
            *site,
            name,
        )

    admin = await new_client(account=account, before_login=place)
    await admin.say(".gm on")
    await admin.say(".gm visible off")
    assert await admin.wait_until(
        lambda: any(
            e.get("message", "").startswith("You are now invisible")
            for e in admin.journal.query(("chat",))
        ),
        5,
    )
    return client, player, admin


@pytest.mark.parametrize("class_", BOOKS)
@pytest.mark.parametrize("arm", LANES)
def test_local_abilities(arm, class_, settings, world, db, eventually, query, temp_account, gm):
    if not os.getenv("WOWSWARM_ABILITY_RESULTS"):
        pytest.skip("Opt in on the isolated realm with WOWSWARM_ABILITY_RESULTS")
    assert settings.host == settings.world_host == "127.0.0.2"
    assert os.getenv("WOWSWARM_PHASE2_AUDIT") == "1"
    site = (800 + 160 * list(BOOKS).index(class_), LANES[arm], -29.55)
    folder = Path(os.environ["WOWSWARM_ABILITY_RESULTS"]) / f"{class_}-{arm}"
    folder.mkdir(parents=True, exist_ok=False)

    async def run(new_client):
        client, player, admin = await setup_lane(
            new_client, class_, site, db, eventually, query, temp_account, gm
        )
        if arm == "scheduler":
            # A separate integration check. The matched comparison above the
            # skill boundary would also measure the independent retreat policy.
            runner = QuestBaseline(
                player,
                None,
                None,
                folder,
                "Gain experience",
                local_planner=LocalQuestPlanner(sustained=True),
                survival=True,
                predictive_mode="active",
            )
            ref = runner.library.latest("fight").ref
            assert ref.revision == ADAPTIVE_FIGHT_REVISION
            async with matched_opponent(client, player, admin, TRAIN, site) as (guid, _):
                target = f"0x{guid:016X}"
                with runner.survival.guarding("fight", target):
                    result = await runner.scheduler.run(ref, target=target)
                assert result.status == "done", result
                assert await client.wait_until(
                    lambda: any(e["target"] == guid for e in player.events(("xp_gained",))), 3
                )
                assert (folder / "abilities.json").exists()
                assert any(
                    key.startswith("ability:") and samples
                    for key, samples in runner.predictions.history.model.private.items()
                )
            return
        report = []
        for phase, entry, pulls in [
            ("training", TRAIN, 8),
            ("familiar", TRAIN, 4),
            ("unfamiliar", UNSEEN, 4),
        ]:
            if phase == "training" and arm != "experienced":
                continue
            skills = QuestSkills({})
            abilities = None
            if arm != "starter":
                memory = folder / "training.json"
                if phase != "training" and arm == "experienced":
                    assert memory.exists()
                abilities = AbilityPolicy(
                    player,
                    folder / f"{phase}.json",
                    seed=11,
                    restore=memory if phase != "training" and arm == "experienced" else None,
                )
            for i in range(pulls):
                row = await bout(client, player, admin, site, entry, skills, abilities)
                report.append(dict(phase=phase, number=i + 1, **row))
                (folder / "results.json").write_text(json.dumps(report, indent=2))
                assert row["end"]["alive"] and row["credit"], (phase, i, row["reason"])

    world(run, timeout=2400)
