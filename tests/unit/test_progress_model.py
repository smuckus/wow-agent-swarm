from dataclasses import asdict, replace

import pytest

from wowswarm.runtime.encounters import EncounterContext
from wowswarm.runtime.intentions import IntentionStore
from wowswarm.runtime.progress_model import ProgressModel

OWNER = "0x0000000000000097"
CONTACT = EncounterContext("contact", 1, 0, 0.8, 0.75, "traversed")


def observation(sequence, *, xp=0, x=0, **data):
    return {
        "character": {"guid": OWNER, "xp": xp, "position": {"x": x, "y": 0}},
        "journal_id": "observations",
        "event_sequence": sequence,
        **data,
    }


def proposal(progress, *, objective="Seek a verified gain"):
    return {
        "objective": objective,
        "prerequisites": [],
        "progress": progress,
        "reconsider_when": [],
        "fallback": "Try another available approach.",
    }


def run_attempt(model, store, action, args, before, after, intention, seconds, **kwargs):
    started = store.replace(intention, before)
    attempt_id = str(after["event_sequence"])
    ended = store.record_attempt(
        after, attempt_id=attempt_id, started_sequence=before["event_sequence"]
    )
    result = model.record_attempt(
        attempt_id,
        action,
        args,
        before=before,
        after=after,
        intention_before=started,
        intention_after=ended,
        seconds=seconds,
        **kwargs,
    )
    return result, ended


def test_verified_progress_failure_and_time_persist_without_other_character_data(tmp_path):
    store = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    model = ProgressModel(tmp_path)
    plan = proposal({"path": ["character", "xp"], "op": "increase"})
    hunt = ("fight", {"target": "northridge wolf"})
    detour = ("fight", {"target": "woodland spider"})
    candidates = [detour, hunt, ("travel", {"destination": "the crossroad"})]
    for before, after, tactic, seconds in (
        (observation(1), observation(2, xp=5), hunt, 8),
        (observation(3, xp=5), observation(4, xp=5), detour, 90),
    ):
        added, intention = run_attempt(model, store, *tactic, before, after, plan, seconds)
        assert added
        duplicated, _ = run_attempt(model, store, *tactic, before, after, plan, seconds)
        assert not duplicated
    model = ProgressModel(tmp_path)
    missed, verified, untried = model.alternatives(after, intention, candidates)
    assert verified["progress"] > missed["progress"]
    assert missed["seconds"] > verified["seconds"]
    assert untried["support"] == 0 and untried["seconds_to_progress"] is None
    assert model.shortlist(after, intention, candidates, limit=1) == [verified]
    # A similar action alone must not suggest an unrelated visible target.
    other = ("fight", {"target": "white stallion"})
    assert model.alternatives(after, intention, [other])[0]["support"] > 0
    assert model.shortlist(after, intention, [detour, other]) == []
    other_goal = {**intention, "objective": "Make a living"}
    assert model.alternatives(after, other_goal, candidates)[1] == verified
    another = {**after, "character": {**after["character"], "guid": "someone-else"}}
    assert not model.shortlist(another, intention, candidates)


def test_outcome_unknown_and_brief_search_inform_time_with_less_progress_evidence(tmp_path):
    store = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    model = ProgressModel()
    plan = proposal({"path": ["character", "xp"], "op": "increase"})
    search = ("search", {"target": "unseen creature"})
    fight = ("fight", {"target": "unseen creature"})
    after = observation(2, x=20)
    run_attempt(model, store, *search, observation(1), after, plan, 9)
    after = observation(4, x=20)
    _, intention = run_attempt(
        model, store, *fight, observation(3, x=20), after, plan, 160, outcome_known=False
    )
    explored, unknown = model.alternatives(after, intention, [search, fight])
    assert 0 < explored["support"] < 1
    assert unknown["support"] == 0 and unknown["time_support"] == 1
    assert unknown["seconds"] > 30


@pytest.mark.parametrize(
    "reason",
    [
        "absent",
        "present",
        "unopened",
        "unaccepted",
        "full",
        "another_corpse",
        "pickup_failed",
        "stale_window",
    ],
)
def test_item_miss_requires_eligible_observed_loot(tmp_path, reason):
    store = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    model = ProgressModel()
    target = "0x0000000000000001"
    plan = proposal({"path": ["inventory", "34"], "op": "increase"})
    item = {"required_item_id": 34, "required_item_count": 2, "inventory_count": 0}
    loot = ("loot", {"target": target})
    views = {
        "inventory": [],
        "quests": {7: {"objectives": [item]}},
        "quest_log": {} if reason == "unaccepted" else {7: {"complete": False}},
        "storage_capacity": {"empty_bag_slots": 0 if reason == "full" else 2},
        "nearby": [
            {"guid": target, "type": "creature", "alive": False, "lootable": True, "distance": 3},
        ],
    }
    before, after = observation(1, **views), observation(4, **views)
    events = (
        [
            {
                "kind": "loot_opened",
                "event_source": "SMSG_LOOT_RESPONSE",
                "journal_id": "observations",
                "sequence": 1 if reason == "stale_window" else 2,
                "guid": 2 if reason == "another_corpse" else 1,
                "items": [{"item": 34}] if reason == "present" else [],
            }
        ]
        if reason != "unopened"
        else []
    )
    if reason == "pickup_failed":
        events.append(
            {
                "kind": "action_failed",
                "action": "inventory",
                "journal_id": "observations",
                "sequence": 3,
            }
        )
    _, intention = run_attempt(model, store, *loot, before, after, plan, 6, loot_events=events)
    [estimate] = model.alternatives(after, intention, [loot])
    assert estimate["time_support"] == 1
    assert estimate["support"] == (1 if reason == "absent" else 0)
    other_item = store.replace(proposal({"path": ["inventory", "35"], "op": "increase"}), after)
    assert model.alternatives(after, other_item, [loot])[0]["support"] == 0


def encounter(record_id, *, tactic="fight", progress=False, duration=12, **extra):
    return {
        "id": record_id,
        "schema_version": 2,
        "learnable": True,
        "duration_seconds": duration,
        "choices": [
            {
                "context": asdict(CONTACT),
                "tactic": tactic,
                "basis": "assigned",
                "at": 2,
                "known_attackers": [],
                "preceding_deaths": 0,
            }
        ],
        "deaths": [],
        "additional_attackers": {},
        "survived_clearance": True,
        "progress_known": True,
        "progress": [{"at": 6, "kind": "quest_kill"}] if progress else [],
        **extra,
    }


def test_combat_estimates_replay_failures_and_exclude_unobserved_outcomes():
    model = ProgressModel()
    fight = encounter("fight", duration=80)
    retreat = encounter("retreat", tactic="retreat", progress=True)
    for record in (
        fight,
        fight,
        retreat,
        {**fight, "id": "unknown", "progress_known": False},
        {**fight, "id": "held-out", "learnable": False},
    ):
        model.update(record)
    stayed, left = (model.estimate(CONTACT, tactic) for tactic in ("fight", "retreat"))
    assert stayed["opportunities"] == 2 and left["opportunities"] == 1
    assert stayed["progress_weight"] == stayed["time_weight"] == 1
    assert stayed["success_weight"] == 0 and left["success_weight"] == 1
    assert stayed["progress"] < left["progress"]
    assert stayed["seconds"] > left["seconds"]
    assert 0 < left["uncertainty"] < 1
    assert model.estimate(replace(CONTACT, phase="approach"), "fight")["support"] == 0
