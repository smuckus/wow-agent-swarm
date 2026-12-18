import asyncio
import json

import pytest

from wowswarm.agent.controller import AgentResult
from wowswarm.agent.swarm import AgentSpec, Swarm, SwarmConfig
from wowswarm.config import ServerSettings


def test_swarm_config_loads_unique_agents_without_credentials(tmp_path):
    path = tmp_path / "swarm.json"
    path.write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "account": "alpha",
                        "character": "Kalore",
                        "password_env": "ALPHA_PASSWORD",
                        "goal": "Find a party",
                    },
                    {
                        "account": "beta",
                        "character": "Mirote",
                        "password_env": "BETA_PASSWORD",
                        "goal": "Help the party",
                        "class": "mage",
                    },
                ]
            }
        )
    )
    config = SwarmConfig.from_json(path)
    assert [agent.agent_id for agent in config.agents] == ["ALPHA-Kalore", "BETA-Mirote"]
    assert config.agents[1].class_ == "mage"
    assert not hasattr(config.agents[0], "password")

    with pytest.raises(ValueError, match="unique account"):
        SwarmConfig(
            (
                AgentSpec("ALPHA", "One", "A_PASSWORD", "goal"),
                AgentSpec("ALPHA", "Two", "B_PASSWORD", "goal"),
            )
        )


def test_swarm_enters_runs_and_closes_every_isolated_agent(monkeypatch, tmp_path):
    events = []

    class FakeClient:
        def __init__(self, settings, account, password, journal_path=None):
            self.account = account
            self.password = password
            self.journal_path = journal_path

        async def connect(self):
            events.append(("connect", self.account))

        async def enter_world(self, character, race, class_, gender):
            events.append(("enter", character, race, class_, gender))

        async def close(self):
            events.append(("close", self.account))

    class FakeMemory:
        def __init__(self, directory, agent_id):
            self.directory = directory
            self.agent_id = agent_id
            events.append(("memory", agent_id))

        def close(self):
            events.append(("memory_close", self.agent_id))

    class FakeRunner:
        def __init__(self, client, backend, memory, goal, limits, long_term_phase=None):
            self.client = client
            self.backend = backend
            self.goal = goal
            self.long_term_phase = long_term_phase

        async def run(self, max_model_calls=None):
            await asyncio.sleep(0)
            events.append(("run", self.client.account, self.goal, self.long_term_phase))
            return AgentResult(
                reason="max_model_calls",
                model_calls=max_model_calls or 0,
                policy_runs=1,
                strategy={"intent": self.goal},
            )

    monkeypatch.setattr("wowswarm.agent.swarm.HeadlessClient", FakeClient)
    monkeypatch.setattr("wowswarm.agent.swarm.AgentMemory", FakeMemory)
    monkeypatch.setattr("wowswarm.agent.swarm.AgentRunner", FakeRunner)

    specs = [
        AgentSpec("ALPHA", "Kalore", "ALPHA_PASSWORD", "Find a party"),
        AgentSpec("BETA", "Mirote", "BETA_PASSWORD", "Help the party", class_="mage"),
    ]
    swarm = Swarm(
        specs,
        server=ServerSettings(),
        inference=object(),
        data_dir=tmp_path,
        env={"ALPHA_PASSWORD": "a", "BETA_PASSWORD": "b"},
        backend_factory=lambda spec, settings: object(),
    )
    results = asyncio.run(swarm.run(max_model_calls=2))
    assert set(results) == {"ALPHA-Kalore", "BETA-Mirote"}
    assert all(result.policy_runs == 1 for result in results.values())
    assert ("enter", "Kalore", "human", "warrior", "male") in events
    assert ("enter", "Mirote", "human", "mage", "male") in events
    assert ("run", "ALPHA", "Find a party", 0.0) in events
    assert ("run", "BETA", "Help the party", 0.5) in events
    assert [event for event in events if event[0] == "close"] == [
        ("close", "ALPHA"),
        ("close", "BETA"),
    ]
    assert [event for event in events if event[0] == "memory_close"] == [
        ("memory_close", "ALPHA-Kalore"),
        ("memory_close", "BETA-Mirote"),
    ]


def test_swarm_retries_a_transient_login_timeout_without_dropping_the_agent(
    monkeypatch, tmp_path
):
    attempts = {"ALPHA": 0, "BETA": 0}
    entered = []

    class FakeClient:
        def __init__(self, settings, account, password, journal_path=None):
            self.account = account

        async def connect(self):
            attempts[self.account] += 1
            if self.account == "BETA" and attempts[self.account] == 1:
                raise TimeoutError("world login timed out")

        async def enter_world(self, character, race, class_, gender):
            entered.append(character)

        async def close(self):
            return None

    class FakeMemory:
        def __init__(self, directory, agent_id):
            self.agent_id = agent_id

        def close(self):
            return None

    class FakeRunner:
        def __init__(self, client, backend, memory, goal, limits, long_term_phase=None):
            self.client = client

        async def run(self, max_model_calls=None):
            return AgentResult(reason="max_model_calls", model_calls=1)

    monkeypatch.setattr("wowswarm.agent.swarm.HeadlessClient", FakeClient)
    monkeypatch.setattr("wowswarm.agent.swarm.AgentMemory", FakeMemory)
    monkeypatch.setattr("wowswarm.agent.swarm.AgentRunner", FakeRunner)
    swarm = Swarm(
        [
            AgentSpec("ALPHA", "Kalore", "A", "goal"),
            AgentSpec("BETA", "Mirote", "B", "goal"),
        ],
        server=ServerSettings(),
        inference=object(),
        data_dir=tmp_path,
        env={"A": "a", "B": "b"},
        backend_factory=lambda spec, settings: object(),
    )

    results = asyncio.run(swarm.run(max_model_calls=1))

    assert set(results) == {"ALPHA-Kalore", "BETA-Mirote"}
    assert entered == ["Kalore", "Mirote"]
    assert attempts == {"ALPHA": 1, "BETA": 2}


def test_swarm_validates_all_password_envs_before_creating_agents(tmp_path):
    swarm = Swarm(
        [AgentSpec("ALPHA", "Kalore", "MISSING", "goal")],
        server=ServerSettings(),
        inference=object(),
        data_dir=tmp_path,
        env={},
    )
    with pytest.raises(ValueError, match="MISSING"):
        swarm._build()
