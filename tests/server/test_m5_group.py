"""Tier 1 M5 foundation: five isolated agents form one in-person party."""

import asyncio
import json

import pytest

from wowswarm.agent import (
    AgentLimits,
    AgentSpec,
    InferenceSettings,
    ModelReply,
    Swarm,
)

pytestmark = pytest.mark.server


class ScriptedBackend:
    def __init__(self, decision):
        self.decision = decision

    async def complete(self, messages):
        return ModelReply(json.dumps(self.decision))


FORM_GROUP = """
async def policy(g):
    invited = set()
    for _ in range(80):
        members = g.party["members"]
        if len(members) >= 5:
            return {"members": len(members)}
        for player in g.nearby(type="player", radius=25):
            guid = player["guid"]
            if guid == g.me["guid"] or guid in invited:
                continue
            result = await g.invite(player)
            if result["result"] == "invited":
                invited.add(guid)
        await g.sleep(0.25)
    return {"result": "failed", "reason": "group_timeout", "members": len(g.party["members"])}
"""


JOIN_GROUP = """
async def policy(g):
    for _ in range(80):
        if g.party["invitation"] is not None:
            return await g.accept_invite()
        await g.sleep(0.25)
    return {"result": "failed", "reason": "invite_timeout"}
"""


def test_swarm_forms_a_five_agent_party_through_in_person_invites(
    settings, temp_account, tmp_path, gm, eventually
):
    accounts = [temp_account() for _ in range(5)]
    # Legal names already known not to collide with the server's reserved-name list.
    character_names = ["Milofego", "Ragokara", "Lorazogo", "Tesinene", "Dazotevu"]
    agents = []
    backends = {}
    env = {}
    for index, account in enumerate(accounts):
        password_env = f"M5_TEST_PASSWORD_{index}"
        env[password_env] = "testpass"
        agent = AgentSpec(
            account=account,
            character=character_names[index],
            password_env=password_env,
            goal=(
                "Form a five-player party using nearby player objects"
                if index == 0
                else "Join the nearby party when invited"
            ),
        )
        agents.append(agent)
        backends[account] = ScriptedBackend(
            {
                "action": "run_policy",
                "intent": "Form the party" if index == 0 else "Join the party",
                "policy": FORM_GROUP if index == 0 else JOIN_GROUP,
                "timeout": 60,
            }
        )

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
    results = asyncio.run(swarm.run(max_model_calls=1))
    assert set(results) == {agent.agent_id for agent in agents}
    for index, agent in enumerate(agents):
        result = results[agent.agent_id]
        assert result.reason == "max_model_calls" and result.policy_runs == 1
        assert result.last_report["reason"] == "finished", result.last_report
        if index == 0:
            assert result.last_report["result"] == {"members": 5}
        else:
            assert result.last_report["result"] == {"result": "joined"}

    names = [agent.character for agent in agents]
    placeholders = ", ".join(["%s"] * len(names))
    rows = eventually(
        "characters",
        "SELECT gm.group_id, c.name, leader.name AS leader_name "
        "FROM group_member gm JOIN groups g ON g.group_id=gm.group_id "
        "JOIN characters c ON c.guid=gm.member_guid "
        "JOIN characters leader ON leader.guid=g.leader_guid "
        f"WHERE c.name IN ({placeholders})",
        *names,
        check=lambda rows: (
            len(rows) == 5
            and {row["name"] for row in rows} == set(names)
            and len({row["group_id"] for row in rows}) == 1
            and all(row["leader_name"] == names[0] for row in rows)
        ),
        before=lambda: gm.execute("saveall"),
    )
    assert len(rows) == 5
    for agent in agents:
        directory = tmp_path / agent.agent_id
        assert (directory / "journal.jsonl").is_file()
        assert (directory / "memory.sqlite3").is_file()
