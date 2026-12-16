"""Tier 1 M5: five agents share an instance and clear its first boss."""

import asyncio
import json
from contextlib import suppress

import pytest

from wowswarm.agent import (
    AgentLimits,
    AgentSpec,
    InferenceSettings,
    ModelReply,
    Swarm,
)
from wowswarm.client.client import HeadlessClient
from wowswarm.client.journal import Journal

pytestmark = pytest.mark.server


FORM_GROUP = """
async def policy(g):
    invited = set()
    for _ in range(80):
        if len(g.party["members"]) >= 5:
            return {"members": len(g.party["members"])}
        for player in g.nearby(type="player", radius=25):
            guid = player["guid"]
            if guid == g.me["guid"] or guid in invited:
                continue
            result = await g.invite(player)
            if result["result"] == "invited":
                invited.add(guid)
        await g.sleep(0.25)
    return {"result": "failed", "reason": "group_timeout"}
"""


JOIN_GROUP = """
async def policy(g):
    for _ in range(80):
        if g.party["invitation"] is not None:
            return await g.accept_invite()
        await g.sleep(0.25)
    return {"result": "failed", "reason": "invite_timeout"}
"""


WAIT_FOR_INSTANCE = """
async def policy(g):
    for _ in range(120):
        if g.me["map"] == 389:
            return {"map": 389}
        await g.sleep(0.25)
    return {"result": "failed", "reason": "instance_timeout", "map": g.me["map"]}
"""


FIGHT_NEAREST = """
async def policy(g, boss_name):
    for _ in range(160):
        if g.me["health"] == 0:
            return {"result": "failed", "reason": "dead"}
        boss = g.nearest(name=boss_name, radius=50)
        if boss is not None and boss.get("health") == 0:
            return {"boss": boss_name, "killed": True, "guid": boss["guid"]}
        live = [
            unit for unit in g.nearby(type="creature", radius=12)
            if unit.get("health", 0) > 0
        ]
        if not live:
            return {"cleared": True}
        target = live[0]
        pos = target["position"]
        me = g.me["position"]
        distance = ((me["x"] - pos["x"]) ** 2 + (me["y"] - pos["y"]) ** 2) ** 0.5
        if distance > 3 and g.me.get("flags", 0) & 0x40000 == 0:
            await g.move_to(pos["x"], pos["y"], pos["z"])
        await g.face(target)
        await g.attack(target)
        await g.sleep(0.2)
    return {"result": "failed", "reason": "target_timeout"}
"""


WATCH_BOSS = """
async def policy(g, boss_name):
    boss_guid = None
    for _ in range(240):
        for event in g.journal(["identified", "unit_changed"]):
            if event.get("name") == boss_name:
                boss_guid = event["guid"]
            if (
                boss_guid is not None
                and event.get("kind") == "unit_changed"
                and event.get("guid") == boss_guid
                and event.get("health") == 0
            ):
                return {"boss": boss_name, "killed": True, "guid": boss_guid}
        await g.sleep(0.5)
    return {"result": "failed", "reason": "boss_timeout"}
"""


ADVANCE_TO_BOSS = """
async def policy(g, boss_x, boss_y, boss_z):
    if g.me["map"] != 389:
        return {"result": "failed", "reason": "not_in_instance"}
    for _ in range(120):
        visible_party = g.nearby(type="player", radius=25)
        if len(visible_party) < 4:
            await g.sleep(0.25)
            continue
        live = [
            unit for unit in g.nearby(type="creature", radius=30)
            if unit.get("health", 0) > 0
        ]
        if live:
            return {"advanced": "blocked"}
        result = await g.move_to(boss_x, boss_y, boss_z)
        return {"advanced": result["result"], "map": g.me["map"]}
    return {"result": "failed", "reason": "group_timeout"}
"""


class DungeonBackend:
    def __init__(self, index, boss):
        self.index = index
        self.boss = boss
        self.calls = 0

    async def complete(self, messages):
        self.calls += 1
        if self.calls == 1:
            return ModelReply(
                json.dumps(
                    {
                        "action": "run_policy",
                        "intent": "Form the five-player party"
                        if self.index == 0
                        else "Join the party",
                        "policy": FORM_GROUP if self.index == 0 else JOIN_GROUP,
                        "timeout": 60,
                    }
                )
            )
        context = json.loads(messages[-1]["content"])
        last = context.get("last_policy_report") or {}
        result = last.get("result")
        if isinstance(result, dict) and result.get("boss") == "Oggleflint" and result.get("killed"):
            return ModelReply(json.dumps({"action": "finish", "summary": "Oggleflint died"}))

        state = context["client_state"]
        if state["me"]["health"] == 0:
            decision = {
                "action": "run_policy",
                "intent": "Wait for the party to finish the boss while observing",
                "policy": WATCH_BOSS,
                "params": {"boss_name": "Oggleflint"},
                "timeout": 120,
            }
            return ModelReply(json.dumps(decision))
        if state["me"]["map"] != 389:
            decision = {
                "action": "run_policy",
                "intent": "Wait until setup places the group in Ragefire Chasm",
                "policy": WAIT_FOR_INSTANCE,
                "timeout": 60,
            }
        else:
            nearby = state["nearby"]
            boss = next((unit for unit in nearby if unit.get("name") == "Oggleflint"), None)
            if boss is not None and boss.get("health") == 0:
                return ModelReply(
                    json.dumps(
                        {
                            "action": "finish",
                            "summary": "The client saw Oggleflint at zero health",
                        }
                    )
                )
            hostile = any(
                unit.get("type") == "creature"
                and unit.get("health", 0) > 0
                and unit.get("distance", 100) <= 15
                for unit in nearby
            )
            if hostile:
                decision = {
                    "action": "run_policy",
                    "intent": "Fight the creature that interrupted travel",
                    "policy": FIGHT_NEAREST,
                    "params": {"boss_name": "Oggleflint"},
                    "timeout": 60,
                }
            else:
                decision = {
                    "action": "run_policy",
                    "intent": "Advance through the cleared corridor toward Oggleflint",
                    "policy": ADVANCE_TO_BOSS,
                    "params": {
                        "boss_x": self.boss[0],
                        "boss_y": self.boss[1],
                        "boss_z": self.boss[2],
                    },
                    "timeout": 120,
                }
        return ModelReply(json.dumps(decision))


def test_five_agent_group_shares_an_instance_and_kills_oggleflint(
    settings, temp_account, tmp_path, query, gm, eventually
):
    accounts = [temp_account() for _ in range(5)]
    character_names = ["Milofego", "Ragokara", "Lorazogo", "Tesinene", "Dazotevu"]
    agents = []
    env = {}
    backends = {}
    for index, (account, name) in enumerate(zip(accounts, character_names, strict=True)):
        password_env = f"M5_DUNGEON_PASSWORD_{index}"
        env[password_env] = "testpass"
        agent = AgentSpec(
            account=account,
            character=name,
            password_env=password_env,
            goal="Form a party, enter Ragefire Chasm and kill Oggleflint",
            race="orc",
            class_="warrior",
        )
        agents.append(agent)
        backends[account] = DungeonBackend(index, (-147.548, 38.7127, -38.8039))

    async def scenario():
        # First login creates the starter inventory and skills. The disposable
        # characters then get a one-handed sword, a health ring and a shield with
        # level-appropriate combat skills. A GM-leveled character starts with
        # level-1 weapon skill, so without this preparation five heroes miss
        # nearly every swing and the real dungeon pull becomes a low-level
        # combat simulation. The disposable defenses let the group traverse to
        # the boss through real server aggro rather than repeatedly grinding
        # every pull in the instance. All these items and skills are removed with
        # the accounts by teardown; no persistent character or economy value is
        # touched (R28).
        async def initialize(agent):
            client = HeadlessClient(settings, agent.account, "testpass")
            try:
                await client.connect()
                await client.enter_world(
                    agent.character, race=agent.race, class_=agent.class_, gender=agent.gender
                )
            finally:
                await client.close()

        await asyncio.gather(*(initialize(agent) for agent in agents))
        for agent in agents:
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT online FROM characters WHERE name=%s",
                agent.character,
                check=lambda rows: len(rows) == 1 and rows[0]["online"] == 0,
                timeout=15,
            )
            row = query(
                "characters",
                "SELECT guid FROM characters WHERE name=%s",
                agent.character,
            )[0]
            gear = {
                item["slot"]: item["item_guid"]
                for item in query(
                    "characters",
                    "SELECT slot, item_guid FROM character_inventory WHERE guid=%s AND bag=0",
                    row["guid"],
                )
            }
            for old_guid, new_item, new_slot in (
                (gear[15], 22378, 15),
                (gear[6], 22702, 6),
                (gear[7], 22061, 7),
                (gear[24], 6673, 11),
                (gear[23], 14002, 16),
            ):
                query(
                    "characters",
                    "UPDATE item_instance SET item_id=%s WHERE guid=%s",
                    new_item,
                    old_guid,
                )
                query(
                    "characters",
                    "UPDATE character_inventory SET item_id=%s, slot=%s WHERE item_guid=%s",
                    new_item,
                    new_slot,
                    old_guid,
                )
            query(
                "characters",
                "UPDATE character_skills SET value=300, max=300 "
                "WHERE guid=%s AND skill IN (43, 95)",
                row["guid"],
            )
            assert query(
                "characters",
                "SELECT skill, value, `max` FROM character_skills "
                "WHERE guid=%s AND skill IN (43, 95) ORDER BY skill",
                row["guid"],
            ) == [
                {"skill": 43, "value": 300, "max": 300},
                {"skill": 95, "value": 300, "max": 300},
            ]
            assert query(
                "characters",
                "SELECT slot, item_id FROM character_inventory "
                "WHERE guid=%s AND slot IN (6, 7, 11, 15, 16) ORDER BY slot",
                row["guid"],
            ) == [
                {"slot": 6, "item_id": 22702},
                {"slot": 7, "item_id": 22061},
                {"slot": 11, "item_id": 6673},
                {"slot": 15, "item_id": 22378},
                {"slot": 16, "item_id": 14002},
            ]

        swarm = Swarm(
            agents,
            server=settings,
            inference=InferenceSettings(),
            data_dir=tmp_path,
            env=env,
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
            backend_factory=lambda spec, _: backends[spec.account],
        )
        swarm_task = asyncio.create_task(swarm.run(max_model_calls=60))
        instance_task: asyncio.Task | None = None
        try:
            names = [agent.character for agent in agents]
            placeholders = ", ".join(["%s"] * len(names))
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT gm.group_id, c.name FROM group_member gm "
                "JOIN characters c ON c.guid=gm.member_guid "
                f"WHERE c.name IN ({placeholders})",
                *names,
                check=lambda rows: len(rows) == 5 and len({row["group_id"] for row in rows}) == 1,
                timeout=30,
                before=lambda: gm.execute("saveall"),
            )

            # Setup intervention: make the disposable adventurers durable enough
            # for a deterministic infrastructure test and
            # place the already-formed party in Ragefire Chasm's shared instance.
            for agent in agents:
                gm.execute(f"character level {agent.character} 60")
                gm.execute(f"tele name {agent.character} rfc")

            async def observe_shared_instance():
                # VMaNGOS removes the temporary instance binding when the last
                # party member disconnects, and Swarm closes every client after
                # it returns. Capture the authoritative shared row while the
                # players are alive in it.
                while True:
                    await asyncio.to_thread(gm.execute, "saveall")
                    rows = await asyncio.to_thread(
                        query,
                        "characters",
                        "SELECT c.map, c.instance, COUNT(*) members FROM characters c "
                        f"WHERE c.name IN ({placeholders}) AND c.map=389 AND c.instance>0 "
                        "GROUP BY c.map, c.instance",
                        *names,
                    )
                    if len(rows) == 1 and rows[0]["members"] == 5:
                        return rows
                    await asyncio.sleep(0.5)

            instance_task = asyncio.create_task(observe_shared_instance())
            results, instance_rows = await asyncio.wait_for(
                asyncio.gather(swarm_task, instance_task), 300
            )
        except BaseException:
            swarm_task.cancel()
            if instance_task is not None:
                instance_task.cancel()
                with suppress(BaseException):
                    await instance_task
            with suppress(BaseException):
                await swarm_task
            raise

        boss_guids = set()
        for agent in agents:
            result = results[agent.agent_id]
            assert result.reason == "model_finished" and result.policy_runs >= 3
            assert result.last_report["reason"] == "finished", result.last_report
            outcome = result.last_report["result"]
            assert outcome["boss"] == "Oggleflint" and outcome["killed"] is True
            boss_guids.add(outcome["guid"])

            events = Journal.load(tmp_path / agent.agent_id / "journal.jsonl")
            assert any(event["kind"] == "teleported" and event["map"] == 389 for event in events)
            assert any(
                event["kind"] == "unit_changed"
                and event.get("guid") == outcome["guid"]
                and event.get("health") == 0
                for event in events
            )
        assert len(boss_guids) == 1  # every agent fought the same instance NPC

        assert instance_rows == [
            {"map": 389, "instance": instance_rows[0]["instance"], "members": 5}
        ]

    asyncio.run(scenario())
