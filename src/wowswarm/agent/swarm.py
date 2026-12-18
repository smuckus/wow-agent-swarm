"""Run several isolated player agents concurrently from one roster."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from wowswarm.agent.backend import InferenceSettings, ModelBackend, OpenAICompatibleBackend
from wowswarm.agent.controller import AgentLimits, AgentResult, AgentRunner
from wowswarm.agent.inference_stream import InferenceStreamBackend
from wowswarm.agent.memory import AgentMemory
from wowswarm.client.client import HeadlessClient
from wowswarm.config import ServerSettings

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class AgentSpec:
    account: str
    character: str
    password_env: str
    goal: str
    race: str = "human"
    class_: str = "warrior"
    gender: str = "male"
    model: str | None = None

    @property
    def agent_id(self) -> str:
        return f"{self.account}-{self.character}"

    @classmethod
    def from_dict(cls, data: dict) -> AgentSpec:
        if not isinstance(data, dict):
            raise ValueError("each swarm agent must be an object")
        account = str(data.get("account", "")).strip().upper()
        character = str(data.get("character", "")).strip()
        password_env = str(data.get("password_env", "")).strip()
        goal = str(data.get("goal", "")).strip()
        if not account or not character or not password_env or not goal:
            raise ValueError("agent needs account, character, password_env and goal")
        if Path(account).name != account or Path(character).name != character:
            raise ValueError("agent account and character must be single path components")
        if not _ENV_NAME.fullmatch(password_env):
            raise ValueError(f"invalid password_env: {password_env!r}")
        return cls(
            account=account,
            character=character,
            password_env=password_env,
            goal=goal,
            race=str(data.get("race", "human")).lower(),
            class_=str(data.get("class", "warrior")).lower(),
            gender=str(data.get("gender", "male")).lower(),
            model=str(data["model"]).strip() if data.get("model") else None,
        )


@dataclass(frozen=True)
class SwarmConfig:
    agents: tuple[AgentSpec, ...]

    def __post_init__(self) -> None:
        if not self.agents:
            raise ValueError("a swarm needs at least one agent")
        ids = [agent.agent_id for agent in self.agents]
        accounts = [agent.account for agent in self.agents]
        characters = [agent.character.lower() for agent in self.agents]
        if len(ids) != len(set(ids)) or len(accounts) != len(set(accounts)):
            raise ValueError("each swarm agent needs a unique account and character")
        if len(characters) != len(set(characters)):
            raise ValueError("swarm character names must be unique")

    @classmethod
    def from_json(cls, path: str | Path) -> SwarmConfig:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("agents"), list):
            raise ValueError("swarm config must contain an agents list")
        return cls(tuple(AgentSpec.from_dict(item) for item in data["agents"]))


@dataclass
class _Resources:
    spec: AgentSpec
    client: HeadlessClient
    memory: AgentMemory
    runner: AgentRunner


BackendFactory = Callable[[AgentSpec, InferenceSettings], ModelBackend]


class Swarm:
    """Own the clients and memories for a roster and run all agent loops together."""

    def __init__(
        self,
        agents: tuple[AgentSpec, ...] | list[AgentSpec],
        *,
        server: ServerSettings,
        inference: InferenceSettings,
        data_dir: str | Path,
        env: dict[str, str],
        limits: AgentLimits | None = None,
        backend_factory: BackendFactory | None = None,
    ) -> None:
        self.config = SwarmConfig(tuple(agents))
        self.server = server
        self.inference = inference
        self.data_dir = Path(data_dir).expanduser()
        self.env = env
        self.limits = limits or AgentLimits()
        self.backend_factory = backend_factory

    def _build(self) -> list[_Resources]:
        missing = [
            spec.password_env for spec in self.config.agents if not self.env.get(spec.password_env)
        ]
        if missing:
            raise ValueError(f"missing agent password environment variables: {', '.join(missing)}")
        resources = []
        total_agents = max(1, len(self.config.agents))
        for index, spec in enumerate(self.config.agents):
            password = self.env[spec.password_env]
            directory = self.data_dir / spec.agent_id
            directory.mkdir(parents=True, exist_ok=True)
            client = HeadlessClient(
                self.server,
                spec.account,
                password,
                journal_path=directory / "journal.jsonl",
            )
            memory = AgentMemory(self.data_dir, agent_id=spec.agent_id)
            settings = replace(self.inference, model=spec.model) if spec.model else self.inference
            backend = (
                self.backend_factory(spec, settings)
                if self.backend_factory is not None
                else OpenAICompatibleBackend(settings)
            )
            backend = InferenceStreamBackend(backend, client)
            runner = AgentRunner(
                client,
                backend,
                memory,
                goal=spec.goal,
                limits=self.limits,
                long_term_phase=index / total_agents,
            )
            resources.append(_Resources(spec, client, memory, runner))
        return resources

    @staticmethod
    async def _enter(resource: _Resources) -> None:
        spec = resource.spec
        attempts = 4
        for attempt in range(attempts):
            try:
                if attempt:
                    reset = getattr(resource.client, "_reset_client_observations", None)
                    if callable(reset):
                        reset()
                await resource.client.connect()
                await resource.client.enter_world(
                    spec.character,
                    race=spec.race,
                    class_=spec.class_,
                    gender=spec.gender,
                )
                return
            except (TimeoutError, ConnectionError, OSError):
                await resource.client.close()
                if attempt + 1 >= attempts:
                    raise
                await asyncio.sleep(min(8.0, 1.5 * (attempt + 1)))

    async def run(self, *, max_model_calls: int | None = None) -> dict[str, AgentResult]:
        resources = self._build()
        tasks: list[asyncio.Task] = []
        try:
            entered = await asyncio.gather(
                *(self._enter(resource) for resource in resources), return_exceptions=True
            )
            failure = next((item for item in entered if isinstance(item, BaseException)), None)
            if failure is not None:
                raise failure
            tasks = [
                asyncio.create_task(
                    resource.runner.run(max_model_calls=max_model_calls),
                    name=f"agent-{resource.spec.agent_id}",
                )
                for resource in resources
            ]
            await asyncio.gather(*tasks)
            return {
                resource.spec.agent_id: task.result()
                for resource, task in zip(resources, tasks, strict=True)
            }
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(
                *(resource.client.close() for resource in resources), return_exceptions=True
            )
            for resource in resources:
                resource.memory.close()
