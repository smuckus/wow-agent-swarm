"""Data and source conventions shared by the live binder and the isolated worker."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class SkillRef:
    name: str
    revision: str


WAITING_FOR_REWARD = "waiting_for_reward_selection"
type Status = Literal["done", "progress", "needs_replan", "waiting_for_reward_selection"]


@dataclass(frozen=True, slots=True)
class SkillResult:
    status: Status
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"done", "progress", "needs_replan", WAITING_FOR_REWARD}:
            raise ValueError(f"invalid skill status: {self.status}")


MAX_REPLAY_BYTES = 512 * 1024
MAX_SOURCE_BYTES = 64 * 1024


def bind_source(source: str) -> dict:
    namespace = {"__name__": "saved_skill", "SkillRef": SkillRef, "SkillResult": SkillResult}
    exec(compile(source, "<saved skill>", "exec", dont_inherit=True), namespace)
    if not callable(namespace.get("run")):
        raise ValueError("saved skill source must define async run(context)")
    return namespace


def pack(value):
    if type(value) in (str, int, float, bool, type(None)):
        return value
    if isinstance(value, SkillRef):
        return ["ref", value.name, value.revision]
    if isinstance(value, SkillResult):
        return ["result", value.status, value.reason]
    if isinstance(value, Mapping):
        return ["map", [[pack(key), pack(item)] for key, item in value.items()]]
    if isinstance(value, (list, tuple)):
        return ["tuple" if isinstance(value, tuple) else "list", [pack(item) for item in value]]
    raise TypeError(f"unsupported replay data: {type(value).__name__}")


def unpack(value):
    if not isinstance(value, list):
        return value
    kind, *parts = value
    if kind == "ref":
        return SkillRef(*parts)
    if kind == "result":
        return SkillResult(*parts)
    if kind == "map":
        return {unpack(key): unpack(item) for key, item in parts[0]}
    if kind == "tuple":
        return tuple(unpack(item) for item in parts[0])
    if kind == "list":
        return [unpack(item) for item in parts[0]]
    raise ValueError("unknown replay value")
