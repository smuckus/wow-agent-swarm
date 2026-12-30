import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from wowswarm.dashboard.consultation_overlay import ConsultationOverlay
from wowswarm.evaluation.consultation import BUDGET, Evidence, consult


def write(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture
def case(tmp_path):
    folder = tmp_path / "Agent"
    folder.mkdir()
    write(tmp_path / "fleet.jsonl", dict(kind="created", guid=1, name="Agent"))
    progress = dict(
        kind="local_progress", level=1, xp=0, quests=[dict(id=3, title="Find", remaining=[])]
    )
    write(
        folder / "decisions.jsonl",
        dict(progress, t=10, seconds_without_progress=0, blockers=[]),
        dict(t=40, kind="tactic", tactic="fight", target="u"),
        dict(
            t=50,
            kind="step",
            action="explore_for",
            args=dict(target="Wolf"),
            result="contact",
            status="needs_replan",
        ),
        dict(
            progress,
            t=110,
            seconds_without_progress=100,
            blockers=[dict(reason="no_xp_or_quest_progress")],
        ),
        dict(t=111, kind="step", action="future", result="hidden", status="done"),
    )
    write(
        tmp_path / "Agent.jsonl",
        dict(t=1, kind="connected", account="private"),
        dict(t=2, kind="quest_info", quest_id=3, details="a" * 3000 + "clue"),
        dict(t=11, kind="chat", message="private"),
        dict(t=12, kind="appeared", type="creature", name="Spider", guid="u"),
        dict(t=13, kind="attack_started", attacker="u", target="0x0000000000000001"),
        dict(t=14, kind="attack_started", attacker="u", target="other"),
    )
    write(
        tmp_path / "Agent-reconnect.jsonl",
        dict(t=90, kind="resurrected"),
        dict(t=91, kind="attack_started", attacker="v", target="0x0000000000000001"),
        dict(t=92, kind="appeared", type="creature", name="Later", guid="v"),
        dict(t=111, kind="xp_gained"),
    )
    return Evidence(tmp_path, "Agent", 1, dict(fight={"description": "Visible enemy"}))


def test_snapshot_filters_by_character_time_and_source(case, tmp_path):
    assert case.replay
    assert case.brief["attack_starts_by_opponent"] == {"Spider": 1, "unknown": 1}
    page = case.read("read_events", {})
    assert page["matches"] == 3
    assert page["rows"][-1]["data"]["attacker_name"] == "Spider"
    assert case.read("read_actions", {})["matches"] == 1
    assert case.read("read_tactics", {"query": "Spider"})["rows"][0]["data"]["target"] == "u"
    first = case.read("read_quest", {})
    assert "clue" not in str(first)
    assert "clue" in str(case.read("read_quest", first["next"]))
    assert case.read("read_manual", {"query": "death"})["matches"]
    assert case.read("read_skill", {"query": "fight"})["matches"] == 1
    with pytest.raises(ValueError, match="current"):
        Evidence(tmp_path, "Agent", None, {})


@pytest.mark.parametrize(
    "name,params",
    [
        ("fight", {}),
        ("read_actions", {"offset": True}),
        ("read_events", {"kind": "connected"}),
        ("read_events", {"path": "x"}),
    ],
)
def test_strict_tool_arguments(case, name, params):
    with pytest.raises(ValueError):
        case.read(name, params)


def tool(name):
    return {"function": {"name": name, "arguments": {}}}


def test_followup_and_overlay(case, monkeypatch):
    updates = []

    async def send(state):
        updates.append(deepcopy(state))

    async def chat(payload):
        if len(payload["messages"]) == 2:
            return dict(message=dict(tool_calls=[tool("read_events")], thinking="private"))
        assert payload["messages"][-1]["role"] == "tool"
        assert "Spider" in payload["messages"][-1]["content"]
        return dict(message=dict(content="Watch out for spiders."))

    result = asyncio.run(consult(case, "model", chat, send))
    assert "private" not in str((result, updates))
    assert updates[0]["reads"] == []
    assert updates[1]["reads"][0]["result"]
    assert updates[-1]["phase"] == "advice"
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr("wowswarm.dashboard.consultation_overlay.time", clock)
    overlay = ConsultationOverlay()
    overlay.put(result)
    overlay.put(updates[0])
    assert overlay.read()["replay"] == updates[-1]
    overlay.put(dict(updates[0], replay=False))
    assert overlay.read()["1"]["name"] == "Agent"
    clock.monotonic = lambda: 61
    assert set(overlay.read()) == {"1"}
    clock.monotonic = lambda: 191
    assert not overlay.read()


def test_tool_limit_and_failure_published(case):
    updates = []

    async def send(state):
        updates.append(state["phase"])

    async def chat(payload):
        return dict(message=dict(tool_calls=[tool("read_actions")]))

    with pytest.raises(ValueError, match="budget"):
        asyncio.run(consult(case, "model", chat, send))
    assert updates.count("investigating") == 2 * BUDGET
    assert updates[-2:] == ["summarizing", "failed"]


def test_incoming_contacts_are_not_the_search_target_or_bystanders():
    from wowswarm.evaluation.quest_baseline import _movement_contact
    from wowswarm.runtime.blockers import BlockerLedger

    def events(kinds, after):
        assert after == 12 and "melee" in kinds
        return [
            dict(attacker="bystander", target="other"),
            dict(attacker="one", attacker_name="Spider", target="player"),
            dict(attacker="one", target="player"),
            dict(attacker="two", attacker_name="Spider", target="player"),
            dict(attacker="three", target="player"),
        ]

    player = SimpleNamespace(events=events)
    before = {"journal_id": "old", "event_sequence": 12}
    after = {"journal_id": "old", "character": {"guid": "player"}, "nearby": []}
    observed = _movement_contact(player, before, after)
    assert observed == [
        dict(guid="one", name="Spider"),
        dict(guid="two", name="Spider"),
        dict(guid="three", name=None),
    ]
    assert not _movement_contact(player, before, dict(after, journal_id="new"))
    ledger = BlockerLedger("player", "Quest")
    ledger.observe(
        dict(
            t=2,
            level=1,
            xp=0,
            quests=[],
            blockers=[dict(reason="no_xp_or_quest_progress")],
            seconds_without_progress=92,
        )
    )
    ledger.step(
        dict(
            action="explore_for",
            args={"target": "Wolf"},
            status="needs_replan",
            result="contact",
            observed_attackers=observed,
        )
    )
    result = ledger.pending()["recent"][0]
    assert result["target"] == "Wolf"
    assert result["observed_attackers"] == observed


def test_review_is_grounded_and_rejects_wrong_owner_or_stale_evidence(case):
    reports = []

    async def publish(state):
        reports.append(deepcopy(state))

    async def chat(payload):
        messages = payload["messages"]
        request = json.loads(messages[1]["content"])
        if "draft" in request:
            assert payload["options"]["num_predict"] == 4096
            assert request["draft"] == "Check the target"
            assert request["prior_reads"][0]["request"] == "read_actions()"
            assert request["observations"]["episode"] == case.brief["episode"]
            action = "read_events"
        else:
            assert payload["options"]["num_predict"] == 2048
            action = "read_actions"
        if len(messages) == 2:
            return dict(message=dict(tool_calls=[tool(action)]))
        return dict(message=dict(content="Check the target"))

    first = asyncio.run(consult(case, "local", chat, publish))
    reviewed = asyncio.run(consult(case, "local", chat, publish, draft=first))
    assert reviewed["session"] != first["session"]
    assert reviewed["reads"][0]["request"] == "read_events()"
    assert reports[-1]["subject"].startswith("Review")
    assert "prior_reads" not in str(reports)
    for mismatch in [dict(guid="2"), dict(episode="older"), dict(cutoff=111)]:
        with pytest.raises(ValueError, match="does not match"):
            asyncio.run(consult(case, "local", chat, publish, draft=first | mismatch))


def test_round_robin_isolates_agents_and_skips_failed_drafts():
    from wowswarm.evaluation.consultation import consultation_rounds

    cases = [SimpleNamespace(name=name, guid=name) for name in ("A", "B", "C")]
    calls = []

    async def run(case, draft):
        calls.append((case.name, draft))
        if case.name == "B":
            raise TimeoutError()
        return dict(owner=case.name)

    async def collect(batch):
        return [row async for row in consultation_rounds(batch, run, deep=True)]

    rows = asyncio.run(collect(cases))
    assert calls == [
        ("A", None),
        ("B", None),
        ("C", None),
        ("A", dict(owner="A")),
        ("C", dict(owner="C")),
    ]
    assert rows[1]["result"]["error"] == "TimeoutError"
    with pytest.raises(ValueError, match="one case"):
        asyncio.run(collect([cases[0], cases[0]]))


def test_missing_evidence_gets_one_correction_within_the_turn_limit(case):
    turns = []

    async def chat(payload):
        messages = payload["messages"]
        turns.append(messages[-1]["content"])
        if len(turns) == 2:
            return dict(message=dict(tool_calls=[tool("read_actions")]))
        return dict(message=dict(content="Check the recorded skill arguments"))

    async def publish(state):
        pass

    result = asyncio.run(consult(case, "local", chat, publish))
    assert "Validation failed" in turns[1]
    assert len(result["corrections"]) == 1
    assert len(result["reads"]) == 1
    assert result["turn"] == 3


def test_replay_preserves_declined_action_and_space_when_other_issues_rank_higher():
    from wowswarm.evaluation.subgoals import selection

    quests = [dict(id=i, title=f"Quest {i}", remaining=[]) for i in range(4)]
    recent = [dict(quest=i, target="") for i in range(3)]
    brief = dict(
        episode="a",
        since=1,
        recent=recent,
        attempts={},
        goal="Play",
        questions=[dict(quest="Quest 3")],
    )
    declined = dict(skill="explore_for", args=dict(target="Bell"), score=-0.0099)
    progress = dict(
        t=2,
        level=2,
        quests=quests,
        declined_plan=declined,
        inventory_forecast=dict(free_slots=0, visits=[]),
    )
    case = Evidence.live(
        dict(name="Mira", guid="0xA"),
        brief,
        progress,
        {},
        [dict(t=2, kind="quest_info", quest_id=3, details="x" * 3000 + "clue")],
        [dict(t=2, kind="local_plan", options=[])],
    )
    assert case.brief["last_ranked_options"] == []
    assert case.brief["inventory_forecast"]["visits"] == []
    for data in (case.brief, selection(case.brief, "Read the quest")):
        assert data["declined_plan"] == declined
        assert data["free_slots"] == 0
        assert data["quest_context"][0]["details"].endswith("clue")


def test_ranked_manual_preserves_full_entries_citations_and_paging(case):
    from wowswarm.reference import load_manual

    manual = load_manual()
    query = "vendor sell inventory full"
    args = {"query": query}
    ids = []
    while args:
        page = case.read("read_manual", args)
        for row in page["rows"]:
            if "data" in row:
                entry = row["data"]
                assert entry["body"] == manual.get(entry["id"])["entry"]["body"]
            if not row.get("char_offset"):
                ids.append(row["id"])
        args = page["next"]
    assert ids == ["m:" + hit["id"] for hit in manual.search(query, limit=20)["matches"]]
    assert ids[0] == "m:vendors_repair"
    assert (
        case.read("read_manual", {"query": "turn in quest"})["rows"][0]["id"] == "m:quests_dialogs"
    )
    assert case.read("read_manual", {"query": "Brill"})["matches"] == 0
    assert case.read("read_manual", {})["matches"] == len(manual.entry_ids)
    assert not case.read("read_events", {"query": query})["matches"]
