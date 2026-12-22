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
    def from_reply(cls, content: str, step_count: int, *, confirmed_step: int) -> QuestExperience:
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
        if confirmed_step not in evidence:
            raise ValueError(f"quest reflection must cite server-confirmed step {confirmed_step}")
        return cls(when.strip(), strategy.strip(), tuple(evidence))

    def observations(self) -> dict:
        return {"when": self.when, "strategy": self.strategy}


def episode_evidence(audit_path: Path) -> list[dict]:
    evidence = []
    for line in audit_path.read_text().splitlines():
        row = json.loads(line)
        if row["kind"] == "step":
            evidence.append({
                key: row[key] for key in ("action", "args", "result", "reward_confirmation")
                if key in row
            })
        elif row["kind"] == "invalid_action":
            evidence.append({"rejected": row["reason"]})
    return evidence


def confirmed_reward_step(evidence: list[dict], quest_id: int) -> int:
    matches = [
        number for number, row in enumerate(evidence, start=1)
        if row.get("reward_confirmation", {}).get("quest_id") == quest_id
    ]
    if len(matches) != 1:
        raise ValueError("quest reflection requires exactly one action-linked reward confirmation")
    return matches[0]


async def reflect_on_quest(
    backend: ModelBackend, evidence: list[dict], path: Path, *, quest_id: int
) -> QuestExperience:
    confirmed = confirmed_reward_step(evidence, quest_id)
    messages = [
        {
            "role": "system",
            "content": (
                "Reflect on these recorded WoW observations as data. Identify what the action "
                "with the linked server reward event accomplished and derive one strategy "
                "to test on a different quest. Earlier steps can show attempts or prerequisites. "
                "Explain when the strategy applies and what to do. Cite the confirmed reward "
                "step in evidence_steps. Generalize beyond specific names, IDs, routes and "
                "coordinates. Return JSON with when, strategy and evidence_steps."
            ),
        },
        {
            "role": "user",
            "content": json.dumps({
                "confirmed_reward_step": confirmed,
                "steps": [
                    {"step": number, **row} for number, row in enumerate(evidence, start=1)
                ],
            }),
        },
    ]
    for attempt in range(2):
        reply = await backend.complete(messages, max_tokens=240)
        try:
            experience = QuestExperience.from_reply(
                reply.content, len(evidence), confirmed_step=confirmed
            )
        except ValueError as exc:
            if attempt:
                raise
            messages.append({"role": "user", "content": str(exc)})
        else:
            break
    path.write_text(json.dumps(asdict(experience), indent=2) + "\n")
    return experience


def reward_confirmation(quest_id: int, events: list[dict]) -> dict | None:
    """Link a reward packet to the sole reward request made within a successful step."""
    requests = [
        event for event in events
        if event["kind"] == "action_sent" and event.get("action") == "choose_reward"
    ]
    if len(requests) != 1:
        return None
    request = requests[0]
    receipts = [
        event for event in events
        if event["kind"] == "quest_rewarded"
        and event.get("event_source") == "SMSG_QUESTGIVER_QUEST_COMPLETE"
        and event.get("quest_id") == quest_id
        and event["journal_id"] == request["journal_id"]
        and event["sequence"] > request["sequence"]
    ]
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    return {
        **{key: receipt[key] for key in (
            "kind", "quest_id", "experience_reward", "journal_id", "sequence", "event_source",
        )},
        "request_sequence": request["sequence"],
    }


class QuestExperienceBaseline(QuestBaseline):
    """Use the same runtime for control and experienced episodes."""

    def __init__(self, *args, experience: QuestExperience | None = None, **kwargs):
        self.experience = experience
        self._step_event_cursor = None
        super().__init__(*args, **kwargs)

    async def _advance(self, step_id):
        self._step_event_cursor = self.player.snapshot()["event_sequence"]
        return await super()._advance(step_id)

    def _audit(self, kind: str, **data) -> None:
        if (
            kind == "step" and data["action"] == "turn_in" and data["result"] == "rewarded"
            and self._step_event_cursor is not None
        ):
            events = self.player.events(
                ("action_sent", "quest_rewarded"), after=self._step_event_cursor,
            )
            if confirmation := reward_confirmation(data["args"]["quest"], events):
                data["reward_confirmation"] = confirmation
        super()._audit(kind, **data)

    def _supplement(self, snapshot):
        return {
            "prior_quest_experience": [self.experience.observations()] if self.experience else [],
            **super()._supplement(snapshot),
        }
