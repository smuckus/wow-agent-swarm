"""One private, evidence-backed consultation per persistent lack of progress."""

import json

from wowswarm.runtime.blockers import BlockerLedger, questions


def observation(t, *, xp=0, left=3, stalled=True, flags=None):
    blockers = (
        list(flags)
        if flags is not None
        else [
            dict(reason="missing_target", quest=1, target="Wolf"),
            dict(reason="unverified_item_source", quest=1, item=5),
        ]
    )
    if stalled:
        blockers.append(dict(reason="no_xp_or_quest_progress", seconds=t))
    return dict(
        t=t,
        level=2,
        xp=xp,
        seconds_without_progress=t if stalled else 0,
        blockers=blockers,
        quests=[
            dict(
                id=1,
                title="Tracking",
                remaining=[
                    dict(kind="kill", name="Wolf", entry=3, left=left),
                    dict(kind="item", name="Hide", entry=5, left=1),
                ],
            )
        ],
    )


def test_one_brief_for_a_thousand_visibility_changes_and_repeated_failures():
    book = BlockerLedger("one", "Level up")
    assert not book.observe(observation(0, stalled=False))
    opened = []
    for t in range(100, 1100):
        book.step(
            dict(
                action="move_by_bearing",
                args={"heading": "E"},
                status="needs_replan",
                result="blocked",
            )
        )
        row = observation(t)
        if t % 2:
            row["blockers"].pop(0)
        row["blockers"].append(dict(reason="action_failed", detail="blocked"))
        row["quests"][0]["remaining"].reverse()
        if brief := book.observe(row):
            opened.append(brief)
    assert len(opened) == 1
    assert len(opened[0]["questions"]) == 2
    latest = book.pending()
    assert len(latest["recent"]) == 1
    assert latest["attempts"] == {"move_by_bearing": 1000}
    assert [q["subject"] for q in latest["questions"]] == ["Hide"]
    assert latest["questions"][0]["reports"] == 1001
    assert book.observe(observation(1100, left=2, stalled=False)) is None
    assert book.pending() is None
    new = book.observe(observation(1200, left=2))
    assert new["attempts"] == {}
    assert not book.acknowledge(opened[0]["episode"])
    assert book.acknowledge(new["episode"])
    assert not book.pending()


def test_restart_keeps_private_stall_and_acknowledgement(tmp_path):
    path = tmp_path / "book.json"
    first = BlockerLedger("a", "Level up", path)
    brief = first.observe(observation(90))
    assert not BlockerLedger("b", "Level up", path).pending()
    assert not BlockerLedger("a", "Other goal", path).pending()
    resumed = BlockerLedger("a", "Level up", path)
    assert not resumed.observe(observation(91))
    assert resumed.pending()["episode"] == brief["episode"]
    assert resumed.acknowledge(brief["episode"])
    resumed = BlockerLedger("a", "Level up", path)
    assert not resumed.observe(observation(92))
    assert not resumed.pending()
    assert resumed.observe(observation(200, xp=40))


def test_objective_identity_uses_entry_and_quest_and_brief_is_bounded():
    book = BlockerLedger("b", "goal")
    row = observation(0, stalled=False, flags=[])
    book.observe(row)
    book.step(dict(action="explore_for", args={"quest": 9}, status="progress", result="x" * 5000))
    row = observation(
        100,
        flags=[
            dict(reason="missing_target", quest=qid, target="Wolf", entry=entry)
            for qid in range(1, 10)
            for entry in (3, 4)
        ],
    )
    assert len(dict(questions(row))) == 18
    brief = book.observe(row)
    assert len(brief["questions"]) == 3 and brief["other_questions"] == 15
    assert len(json.dumps(brief)) < 1600


def test_reconsider_requires_new_play_and_retains_the_last_trial(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = BlockerLedger("agent", "goal", path)
    episode = ledger.observe(observation(90))["episode"]
    action = dict(skill="move_by_bearing", args=dict(heading="S", yards=30))
    assert ledger.acknowledge(episode, actions=[action])
    ledger.reconsider()
    assert ledger.pending() is None
    ledger.step(
        dict(action="move_by_bearing", args=action["args"], status="done", result="arrived")
    )
    ledger.record_trial(episode, **action, status="done", verified=["moved"])
    ledger = BlockerLedger("agent", "goal", path)
    ledger.reconsider()
    experiment = ledger.pending()["previous_experiment"]
    assert experiment["proposed"] == [action]
    assert experiment["last_trial"]["verified"] == ["moved"]
    assert "previous_experiment" not in ledger.observe(observation(200, xp=30))
