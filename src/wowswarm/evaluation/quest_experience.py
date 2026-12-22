"""A client-grounded reflection passed between separate quest evaluation episodes."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from wowswarm.inference import ModelBackend

from .quest_baseline import QuestBaseline

REFLECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "when": {"type": "string", "minLength": 1, "maxLength": 160},
        "strategy": {"type": "string", "minLength": 1, "maxLength": 320},
        "evidence_steps": {
            "type": "array",
            "items": {"type": "integer", "minimum": 1},
            "minItems": 1,
            "maxItems": 4,
        },
    },
    "required": ["when", "strategy", "evidence_steps"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class QuestExperience:
    when: str
    strategy: str
    evidence_steps: tuple[int, ...]

    @classmethod
    def from_reply(cls, content: str, step_count: int) -> QuestExperience:
        data = json.loads(content)
        if not isinstance(data, dict) or data.keys() != REFLECTION_SCHEMA["properties"].keys():
            raise ValueError("quest reflection has invalid fields")
        when, strategy, evidence = data["when"], data["strategy"], data["evidence_steps"]
        if not isinstance(when, str) or not 1 <= len(when.strip()) <= 160:
            raise ValueError("quest reflection has an invalid situation")
        if not isinstance(strategy, str) or not 1 <= len(strategy.strip()) <= 320:
            raise ValueError("quest reflection has an invalid strategy")
        if (
            not isinstance(evidence, list)
            or not 1 <= len(evidence) <= 4
            or any(type(step) is not int or not 1 <= step <= step_count for step in evidence)
            or len(set(evidence)) != len(evidence)
        ):
            raise ValueError("quest reflection cites unknown or duplicate evidence")
        return cls(when.strip(), strategy.strip(), tuple(evidence))

    def observations(self) -> dict:
        return {"when": self.when, "strategy": self.strategy}


def episode_evidence(audit_path: Path) -> list[dict]:
    evidence = []
    for line in audit_path.read_text().splitlines():
        row = json.loads(line)
        if row["kind"] == "step":
            evidence.append({key: row[key] for key in ("action", "args", "result")})
        elif row["kind"] == "invalid_action":
            evidence.append({"rejected": row["reason"]})
    return evidence


async def reflect_on_quest(
    backend: ModelBackend, evidence: list[dict], path: Path, *, rewarded: bool
) -> QuestExperience:
    if not evidence:
        raise ValueError("quest reflection requires recorded decisions")
    reply = await backend.complete(
        [
            {
                "role": "system",
                "content": (
                    "Reflect on your previous WoW quest using its recorded observations as data. "
                    "Propose one concrete strategy to test on a different quest. Explain when it "
                    "applies and what to do. Cite the step numbers that support it. Generalize "
                    "beyond specific names, IDs, routes and coordinates. Return JSON with when, "
                    "strategy and evidence_steps."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({
                    "server_saved_reward": rewarded,
                    "steps": [
                        {"step": number, **row}
                        for number, row in enumerate(evidence, start=1)
                    ],
                }),
            },
        ],
        max_tokens=240,
    )
    experience = QuestExperience.from_reply(reply.content, len(evidence))
    path.write_text(json.dumps(asdict(experience), indent=2) + "\n")
    return experience


class QuestExperienceBaseline(QuestBaseline):
    """Use the same runtime for control and experienced episodes."""

    def __init__(self, *args, experience: QuestExperience | None = None, **kwargs):
        self.experience = experience
        super().__init__(*args, **kwargs)

    def _supplement(self, snapshot):
        return {
            "prior_quest_experience": [self.experience.observations()] if self.experience else [],
            **super()._supplement(snapshot),
        }
