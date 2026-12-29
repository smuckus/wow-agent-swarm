import asyncio
import json
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.quest_experience import (
    QuestExperience,
    confirmed_recipient_search,
    episode_evidence,
    reflect_on_quest,
    reward_confirmation,
)


def reward_events():
    return [
        {
            "kind": "action_sent",
            "action": "choose_reward",
            "journal_id": "training",
            "sequence": 9,
        },
        {
            "kind": "quest_rewarded",
            "event_source": "SMSG_QUESTGIVER_QUEST_COMPLETE",
            "quest_id": 783,
            "experience_reward": 40,
            "journal_id": "training",
            "sequence": 11,
        },
    ]


def test_reflection_requires_the_numbered_server_confirmed_step(tmp_path):
    confirmation = reward_confirmation(783, reward_events())
    assert confirmation["request_sequence"] == 9
    assert confirmation["sequence"] == 11
    ignored = {"action": "talk", "args": {"target": "Guard"}, "result": "gossip"}
    advanced = {
        "action": "turn_in",
        "args": {"quest": 783},
        "result": "rewarded",
        "reward_confirmation": confirmation,
    }
    audit = tmp_path / "decisions.jsonl"
    audit.write_text(
        "".join(json.dumps({"kind": "step", **row}) + "\n" for row in (ignored, advanced))
    )
    evidence = episode_evidence(audit)
    lesson = {
        "when": "Turning in an accepted delivery quest.",
        "action": "turn_in",
        "strategy": "Read the objective for the recipient, then verify the reward.",
        "evidence_steps": [2],
    }
    replies = iter([{**lesson, "evidence_steps": [1]}, lesson])

    async def complete(messages, *, max_tokens):
        body = json.loads(messages[1]["content"])
        assert body == {
            "confirmed_reward_step": 2,
            "steps": [{"step": 1, **ignored}, {"step": 2, **advanced}],
        }
        assert max_tokens == 240
        return SimpleNamespace(content=json.dumps(next(replies)))

    path = tmp_path / "experience.json"
    result = asyncio.run(
        reflect_on_quest(SimpleNamespace(complete=complete), evidence, path, quest_id=783)
    )
    assert json.loads(path.read_text()) == lesson
    assert result.observations() == {key: lesson[key] for key in ("when", "action", "strategy")}


@pytest.mark.parametrize("steps", [[], [0], [3], [True], [1, 1], [1]])
def test_quest_reflection_rejects_missing_or_invalid_confirmation_references(steps):
    with pytest.raises(ValueError, match="evidence|server-confirmed"):
        QuestExperience.from_reply(
            json.dumps(
                {
                    "when": "Delivery",
                    "action": "turn_in",
                    "strategy": "Read the objective",
                    "evidence_steps": steps,
                }
            ),
            [{"action": "talk"}, {"action": "turn_in"}],
            confirmed_step=2,
        )


def test_quest_reflection_rejects_a_different_action_even_with_a_valid_citation():
    with pytest.raises(ValueError, match="confirmed player action"):
        QuestExperience.from_reply(
            json.dumps(
                {
                    "when": "Delivery",
                    "action": "talk",
                    "strategy": "Repeat the conversation",
                    "evidence_steps": [2],
                }
            ),
            [{"action": "talk"}, {"action": "turn_in"}],
            confirmed_step=2,
        )


def test_reward_confirmation_rejects_wrong_quest_ambiguous_request_and_unrelated_events():
    sent, receipt = reward_events()
    assert reward_confirmation(804, [sent, receipt]) is None
    assert reward_confirmation(783, [receipt]) is None
    assert reward_confirmation(783, [sent, {**sent, "sequence": 10}, receipt]) is None
    assert reward_confirmation(783, [sent, {**receipt, "sequence": 8}]) is None
    assert reward_confirmation(783, [sent, {**receipt, "journal_id": "other"}]) is None
    assert reward_confirmation(783, [sent, {**receipt, "event_source": "client"}]) is None


def test_recipient_reflection_requires_both_the_search_and_reward(tmp_path):
    search = {
        "action": "search_nearby",
        "args": {"target": "Guard Smith"},
        "result": "within 4 yards of Guard Smith",
    }
    reward = {
        "action": "turn_in",
        "args": {"target": "Guard Smith"},
        "result": "rewarded",
        "reward_confirmation": reward_confirmation(783, reward_events()),
    }
    unrelated = {**search, "args": {"target": "Quest giver"}}
    evidence = [unrelated, search, reward]
    with pytest.raises(ValueError, match="one successful search"):
        confirmed_recipient_search([unrelated, reward, search], 2)
    assert confirmed_recipient_search(evidence, 3) == 2
    lesson = {
        "when": "A quest names an out-of-sight recipient.",
        "action": "search_nearby",
        "strategy": "Use the quest's directions to search for the recipient.",
        "evidence_steps": [2, 3],
    }
    replies = iter(
        [
            {**lesson, "evidence_steps": [3]},
            {**lesson, "strategy": "Look for Guard Smith."},
            lesson,
        ]
    )

    async def complete(messages, *, max_tokens):
        body = json.loads(messages[1]["content"])
        assert body["recipient_search_step"] == 2
        assert body["confirmed_reward_step"] == 3
        assert body["observed_quest"] == {"objective": "Speak to Guard Smith."}
        return SimpleNamespace(content=json.dumps(next(replies)))

    path = tmp_path / "experience.json"
    result = asyncio.run(
        reflect_on_quest(
            SimpleNamespace(complete=complete),
            evidence,
            path,
            quest_id=783,
            recipient_context={"objective": "Speak to Guard Smith."},
        )
    )
    assert result.action == "search_nearby"
    assert json.loads(path.read_text()) == lesson
