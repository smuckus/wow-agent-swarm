import json

from wowswarm.evaluation.dreaming import capture_hour, review_hour


def test_dreamer_can_read_success_and_failure_then_filters_unseen_citations():
    rewarded = {
        "id": "J3",
        "second": 3500,
        "source": "client.jsonl",
        "raw": {
            "kind": "quest_rewarded",
            "quest_id": 45,
        },
    }
    wrong_npc = [
        {
            "id": f"P{index}",
            "second": index * 350,
            "source": "decisions.jsonl",
            "raw": {
                "kind": "step",
                "action": "turn_in",
                "status": "needs_replan",
                "result": "Wrong recipient",
                "args": {"quest": 45},
            },
        }
        for index in (1, 2)
    ]
    quest_text = {
        "id": "J1",
        "second": 2,
        "source": "client.jsonl",
        "raw": {
            "kind": "quest_info",
            "quest_id": 45,
            "objective_text": "Find the other recipient.",
        },
    }
    whisper = {
        "id": "J2",
        "second": 3,
        "source": "client.jsonl",
        "raw": {
            "kind": "chat",
            "chat_type": "whisper",
            "message": "Private conversation.",
        },
    }
    replies = iter(
        [
            {
                "status": "investigate",
                "notes": "",
                "proposals": [],
                "reads": [
                    {"view": "client", "quest_id": 45},
                    {"view": "client", "ids": ["J2"]},
                ],
            },
            {
                "status": "complete",
                "notes": "",
                "reads": [],
                "proposals": [
                    {
                        "kind": "skill",
                        "when": "A quest is active",
                        "change": "Change the combat skill.",
                        "verify": "Watch for a quest reward event.",
                        "evidence": ["J1", "J2"],
                    },
                ],
            },
            {
                "status": "complete",
                "notes": "",
                "reads": [],
                "proposals": [
                    {
                        "kind": "lesson",
                        "when": "Recipient differs",
                        "change": "Read the quest text.",
                        "verify": "Watch for a quest reward event.",
                        "evidence": ["P2", "J1", "J3"],
                    },
                    {
                        "kind": "skill",
                        "when": "A quest is active",
                        "change": "Change the combat skill.",
                        "verify": "Watch for a quest reward event.",
                        "evidence": ["J1", "J2"],
                    },
                    {
                        "kind": "lesson",
                        "when": "A quest is active",
                        "change": "Try the old recipient.",
                        "verify": "Inspect the quest text.",
                        "evidence": ["J1", "P1"],
                    },
                ],
            },
        ]
    )

    seen_feedback = []

    def reply(messages, schema, tokens):
        assert "Private conversation." not in json.dumps(messages)
        seen_feedback.extend(
            message["content"] for message in messages if "review_feedback" in message["content"]
        )
        return next(replies), 10

    result = review_hour([rewarded, quest_text, whisper, *wrong_npc], reply, turns=3)
    assert len(seen_feedback) == 1
    assert result["proposals"][0]["evidence"] == ["P2", "J1", "J3"]
    assert [p["evidence"] for p in result["rejected_proposals"]] == [
        ["J1", "J2"],
        ["J1", "P1"],
    ]
    assert result["history_reads"][1]["page"]["matches"] == 0


def test_dreamer_bounds_reads_and_caps_hour_window(tmp_path):
    (tmp_path / "client.jsonl").write_text(
        '{"t":99,"kind":"snapshot"}\n'
        '{"t":100,"kind":"snapshot"}\n'
        '{"t":3699,"kind":"snapshot"}\n'
        '{"t":3700,"kind":"snapshot"}\n'
        '{"t":3701'
    )
    events = capture_hour(tmp_path, 100)
    assert [(row["id"], row["second"]) for row in events] == [("J2", 0), ("J3", 3599)]
    calls = []

    def reply(messages, schema, tokens):
        calls.append(tokens)
        return {"status": "investigate", "reads": [{"view": "client"}], "proposals": []}, 50

    report = review_hour(events, reply, turns=30, generated_tokens=150, turn_tokens=55)
    assert calls == [55, 55, 50]
    assert report["status"] == "budget_exhausted"
    assert len(report["history_reads"]) == 3
    assert report["proposals"] == []
