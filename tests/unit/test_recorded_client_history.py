import json

from wowswarm.evaluation.client_history import RecordedClientHistory


def event(record_id, raw, *, second=0, source="client.jsonl"):
    return {"id": record_id, "second": second, "source": source, "raw": raw}


def test_history_filters_client_visibility_and_pages_recorded_fields():
    quest = {
        "kind": "quest_info",
        "quest_id": 1517,
        "details": "Find Spirit Rock.",
        "choice_rewards": [{"item": 42}],
        "source_item_id": 6635,
    }
    snapshot = {"kind": "snapshot", "character": {"alive": True}, "nearby": [{"entry": 5891}]}
    history = RecordedClientHistory(
        [
            event("J1", quest),
            event("J2", {"kind": "chat", "chat_type": "whisper", "message": "private"}),
            event("J3", {"kind": "quest_info", "quest_id": 1516}),
            event("J4", snapshot, second=3600),
            event(
                "P1",
                {
                    "kind": "planner_input",
                    "messages": [
                        {"role": "system", "content": "planner instructions"},
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "observations": {"inventory": [{"item": 6635}]},
                                    "inspection_dialogue": [
                                        {"section": "quests", "details": "observed text"}
                                    ],
                                }
                            ),
                        },
                    ],
                },
                source="decisions.jsonl",
            ),
        ]
    )

    first = history.read(limit=1)
    assert first["rows"][0]["data"] == quest
    assert first["matches"] == 3
    assert [row["id"] for row in history.read(**first["next"])["rows"]] == ["J3", "J4"]
    assert history.read(kind="quest_info", quest_id=1517)["rows"][0]["data"] == quest
    assert history.read(ids=["J2"])["matches"] == 0
    assert history.read(view="planner_view")["rows"][0]["data"] == {
        "observations": {"inventory": [{"item": 6635}]},
        "inspection_dialogue": [{"section": "quests", "details": "observed text"}],
    }
    assert history.catalog()["client_snapshot_count"] == 1


def test_history_chunk_cursor_preserves_oversize_text_and_resumes_at_next_record():
    quest = {"kind": "quest_info", "details": 'path\n"quote" 雪 ' * 200}
    history = RecordedClientHistory(
        [
            event("J1", quest),
            event("J2", {"kind": "quest_log", "quests": []}),
        ]
    )

    cursor = {"offset": 0, "chunk_offset": 0}
    chunks = []
    while cursor["offset"] == 0:
        page = history.read(**cursor, max_chars=512)
        (chunk,) = page["rows"]
        assert len(json.dumps(page["rows"], ensure_ascii=False, separators=(",", ":"))) <= 512
        assert chunk["char_offset"] == cursor["chunk_offset"]
        chunks.append(chunk["json_chunk"])
        cursor = page["next"]
    assert json.loads("".join(chunks)) == quest
    assert history.read(**cursor)["rows"][0]["id"] == "J2"
