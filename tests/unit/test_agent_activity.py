from wowswarm.agent.activity import build_activity, summarize_policy_report
from wowswarm.client.client import HeadlessClient
from wowswarm.config import ServerSettings


def test_agent_activity_contains_bounded_plan_report_and_private_communications():
    client = HeadlessClient(ServerSettings(), "SECRET_ACCOUNT", "SECRET_PASSWORD")
    client.mails[7] = {"sender_name": "Loravune"}
    client.journal.record("chat", chat_type="whisper", sender="Nobody", message="ignored")
    client.journal.record("chat", chat_type="say", sender="Ragokara", message="Meet at the forge")
    client.journal.record("said", message="On my way")
    client.journal.record(
        "mail_sent", recipient="Loravune", subject="Route", body="Follow the east tunnel", money=0
    )
    client.journal.record("mail_read", mail_id=7, subject="Ready", body="I am ready")
    decision = type(
        "Decision",
        (),
        {
            "action": "run_skill",
            "intent": "Coordinate travel",
            "summary": "",
            "skill_name": "send_route",
        },
    )()

    activity = build_activity(
        client,
        goal="Bring the group to the dungeon",
        turn=4,
        strategy={
            "intent": "Meet the party",
            "plan": ["Rally at the forge", "Enter together"],
            "expectation": "Five visible players gather",
        },
        phase="thinking",
        last_report={
            "reason": "finished",
            "detail": "",
            "duration": 1.23456,
            "result": {"moved": "arrived"},
            "logs": ["waiting"],
            "failed_actions": [
                {"action": "move_to", "reason": "no_path", "args": [{"secret": "not copied"}]}
            ],
        },
        decision=decision,
    )

    assert activity["goal"] == "Bring the group to the dungeon"
    assert activity["turn"] == 4 and activity["phase"] == "thinking"
    assert activity["strategy"] == {
        "intent": "Meet the party",
        "plan": ["Rally at the forge", "Enter together"],
        "expectation": "Five visible players gather",
    }
    assert activity["decision"] == {
        "action": "run_skill",
        "intent": "Coordinate travel",
        "summary": "",
        "skill": "send_route",
    }
    assert activity["last_report"] == {
        "reason": "finished",
        "detail": "",
        "duration": 1.235,
        "result": '{"moved":"arrived"}',
        "logs": ["waiting"],
        "failed_actions": [{"action": "move_to", "reason": "no_path"}],
    }
    assert activity["messages"] == [
        {
            "kind": "say",
            "from": "Ragokara",
            "to": "",
            "subject": "",
            "text": "Meet at the forge",
        },
        {
            "kind": "say",
            "from": "self",
            "to": "",
            "subject": "",
            "text": "On my way",
        },
        {
            "kind": "mail",
            "from": "",
            "to": "Loravune",
            "subject": "Route",
            "text": "Follow the east tunnel",
        },
        {
            "kind": "mail",
            "from": "Loravune",
            "to": "",
            "subject": "Ready",
            "text": "I am ready",
        },
    ]
    assert "SECRET" not in str(activity)


def test_policy_report_summary_bounds_large_outputs():
    report = summarize_policy_report(
        {
            "reason": "finished",
            "detail": "x" * 1000,
            "duration": 2,
            "result": "y" * 5000,
            "logs": ["z" * 2000] * 20,
            "failed_actions": [{"action": "a", "reason": "b" * 500, "args": ["ignored"]}] * 20,
        }
    )

    assert len(report["detail"]) == 500
    assert len(report["result"]) == 1000
    assert len(report["logs"]) == 8 and all(len(line) == 500 for line in report["logs"])
    assert len(report["failed_actions"]) == 8
    assert report["failed_actions"][0] == {"action": "a", "reason": "b" * 200}


def test_agent_activity_includes_a_bounded_long_term_reasoning_journal():
    client = HeadlessClient(ServerSettings(), "test", "test")
    for turn in range(1, 11):
        client.journal.record(
            "long_term_reasoning",
            turn=turn,
            summary=f"turn {turn} " + "s" * 1000,
            diagnosis="d" * 600,
            next_test="n" * 600,
            memory_updates=2,
            strategy_updated=True,
            model_turns=3,
            duration_seconds=12.3456,
        )

    activity = build_activity(
        client,
        goal="Find the next settlement",
        turn=10,
        strategy={"intent": "Travel", "plan": [], "expectation": "New ground"},
        phase="thinking",
        last_report=None,
    )

    reasoning = activity["reasoning"]
    assert len(reasoning) == 8
    assert reasoning[-1]["turn"] == 10
    assert len(reasoning[-1]["summary"]) == 600
    assert len(reasoning[-1]["diagnosis"]) == 400
    assert len(reasoning[-1]["next_test"]) == 400
    assert reasoning[-1]["memory_updates"] == 2
    assert reasoning[-1]["strategy_updated"] is True
    assert reasoning[-1]["model_turns"] == 3
    assert reasoning[-1]["duration_seconds"] == 12.346
