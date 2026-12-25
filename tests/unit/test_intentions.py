import pytest

from wowswarm.runtime.intentions import IntentionStore, parse_intention

OWNER = "0x0000000000000097"
QUEST = "Kobold Camp Cleanup"
RECIPE = "Minor Healing Potion"


def observation(sequence=1, *, journal="one", **data):
    return {
        "journal_id": journal,
        "event_sequence": sequence,
        "character": {"guid": OWNER, "xp": 0, "alive": True},
        **data,
    }


def quest_intention():
    return {
        "objective": f"Earn kill credit for {QUEST}",
        "prerequisites": [{"path": ["quest_log", QUEST], "op": "present"}],
        "progress": {"path": ["quest_log", QUEST, "counts", "0"], "op": "increase"},
        "reconsider_when": [
            {"path": ["quest_log", QUEST, "complete"], "op": "equals", "value": True}
        ],
        "fallback": "Investigate the offer or pursue a different objective.",
        "max_unproven_attempts": 2,
    }


def craft_intention(progress):
    return {
        "objective": f"Craft a {RECIPE}",
        "prerequisites": [
            {"path": ["recipes", RECIPE, "can_craft"], "op": "equals", "value": True},
            {"path": ["inventory", "3371"], "op": "at_least", "value": 1},
        ],
        "progress": progress,
        "reconsider_when": [{"path": ["inventory", "118"], "op": "at_least", "value": 1}],
        "fallback": "Check the recipe and source missing reagents.",
    }


def test_quest_offer_xp_and_completed_fights_do_not_establish_intention_progress(tmp_path):
    store = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    data = {"quests": {7: {"title": QUEST}}, "dialog": {"quest_id": 7, "title": QUEST}}
    proposal = quest_intention()
    unknown = store.replace(proposal, observation(**data))
    assert unknown["status"] == "investigate"
    assert unknown["prerequisites"][0]["status"] == "uncertain"

    offered = observation(2, quest_log={}, **data)
    refused = store.observe(offered)
    assert refused["status"] == "reconsider"
    assert refused["reason"] == "prerequisite_contradicted"
    assert refused["evidence"] == {"journal_id": "one", "sequence": 2}
    offered["character"]["xp"] += 50
    assert store.record_attempt(offered, attempt_id="fight-1")["progress"]["verified_count"] == 0

    log = {7: {"counts": [0], "complete": False}}
    assert store.observe(observation(3, quest_log=log, **data))["status"] == "ready"
    for number in (4, 5):
        snapshot = observation(number, quest_log=log, **data)
        snapshot["character"].update(target=f"mob-{number}", xp=number * 100)
        result = store.record_attempt(snapshot, attempt_id=f"fight-{number}")
        assert store.record_attempt(snapshot, attempt_id=f"fight-{number}") == result
    assert result["status"] == "reconsider"
    assert result["reason"] == "attempts_without_verified_progress"
    assert result["progress"]["verified_count"] == 0
    assert store.replace(proposal, snapshot) == result

    log[7]["counts"][0] = 1
    verified = store.observe(observation(6, quest_log=log, **data))
    assert verified["status"] == "ready"
    assert verified["unproven_attempts"] == 0
    assert verified["review_due"]
    resumed = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    assert resumed.observe(observation(7, quest_log=log, **data))["review_due"]
    renewed = resumed.replace(proposal, observation(8, quest_log=log, **data))
    assert not renewed["review_due"]
    assert renewed["progress"]["verified_count"] == 1
    assert verified["progress"]["last_verified"] == {
        "journal_id": "one",
        "sequence": 6,
        "before": 0,
        "observed": 1,
    }


def test_rewording_fallback_and_changing_proof_do_not_zero_failed_attempts(tmp_path):
    store = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    data = {"quests": {7: {"title": QUEST}}, "quest_log": {7: {"counts": [0], "complete": False}}}
    spec = quest_intention()
    store.replace(spec, observation(**data))
    store.record_attempt(observation(2, **data))
    store.record_attempt(observation(3, **data))
    revised = dict(spec, fallback="Inspect a different page.", prerequisites=[])
    assert store.replace(revised, observation(4, **data))["unproven_attempts"] == 2
    revised["progress"] = {"op": "increase", "path": ["character", "xp"]}
    view = store.replace(revised, observation(5, **data))
    assert view["reason"] == "attempts_without_verified_progress"
    assert view["progress"]["verified_count"] == 0
    assert (
        store.replace(dict(revised, objective="Explore"), observation(6, **data))[
            "unproven_attempts"
        ]
        == 0
    )


def test_crafting_observed_inventory_change_survives_death_and_restart(tmp_path):
    path = tmp_path / "intention.sqlite"
    store = IntentionStore(path, OWNER)
    proposal = craft_intention({"path": ["inventory", "118"], "op": "increase"})
    data = {
        "inventory": [{"entry": 3371, "name": "Empty Vial", "count": 1}],
        "recipes": [{"recipe": 2330, "name": RECIPE, "can_craft": True}],
    }
    assert store.replace(proposal, observation(**data))["status"] == "ready"
    dead = observation(2, **data)
    dead["character"].update(alive=False, ghost=True, target="none")
    assert store.observe(dead)["objective"] == proposal["objective"]
    store = IntentionStore(path, OWNER)
    restarted = observation(journal="two", **data)
    assert store.observe(restarted)["objective"] == proposal["objective"]
    assert (
        store.record_attempt(restarted, attempt_id="cast", started_sequence=0)["progress"][
            "verified_count"
        ]
        == 0
    )

    output = observation(
        2,
        journal="two",
        inventory=[{"entry": 118, "name": RECIPE, "count": 1}],
        recipes=[{"recipe": 2330, "name": RECIPE, "can_craft": False}],
    )
    result = store.record_attempt(output, attempt_id="craft", started_sequence=1)
    assert result["status"] == "reconsider"
    assert result["reconsider_when"][0]["status"] == "confirmed"
    assert result["progress"]["last_verified"]["observed"] == 1
    assert result["progress"]["verified_count"] == 1
    assert result["unproven_attempts"] == 0
    assert store.observe(output)["progress"]["verified_count"] == 1
    assert store.observe(restarted)["progress"]["verified_count"] == 1


def test_receipts_require_fresh_journal_exact_subject_and_client_confirmation(tmp_path):
    store = IntentionStore(tmp_path / "intention.sqlite", OWNER)
    spec = craft_intention({"event": "crafted", "match": {"recipe": 2330}})
    data = {
        "inventory": [{"entry": 3371, "count": 1}],
        "recipes": [{"recipe": 2330, "name": RECIPE, "can_craft": True}],
    }
    store.replace(spec, observation(10, **data))
    assert store.pending_receipts("one") == ("crafted", 10)
    assert store.pending_receipts("two") == ("crafted", 0)
    assert store.observe(observation(14, **data))["progress"]["verified_count"] == 0
    assert store.pending_receipts("one") == ("crafted", 10)

    receipt = {
        "journal_id": "one",
        "kind": "crafted",
        "event_source": "client",
        "recipe": 2330,
        "outputs": [{"item": 118, "count": 1}],
    }
    events = [
        {**receipt, "sequence": 9},
        {**receipt, "sequence": 11, "recipe": 2329},
        {**receipt, "sequence": 12, "journal_id": "another"},
        {**receipt, "sequence": 13, "outputs": []},
        {**receipt, "sequence": 14, "event_source": "authored"},
        {**receipt, "sequence": 16},
    ]
    assert store.observe(observation(14, **data), events)["progress"]["verified_count"] == 0
    events.append({**receipt, "sequence": 15})
    result = store.record_attempt(
        observation(15, **data), events, attempt_id="craft", started_sequence=14
    )
    assert result["progress"]["last_verified"] == {
        "journal_id": "one",
        "sequence": 15,
        "event": "crafted",
        "observed": {"recipe": 2330},
    }
    assert store.observe(observation(15, **data), events)["progress"]["verified_count"] == 1


def test_intention_validates_proposals_and_observation_owner(tmp_path):
    path = tmp_path / "intention.sqlite"
    store = IntentionStore(path, OWNER)
    for change in (
        {"progress": {"event": "action_sent", "match": {"action": "craft"}}},
        {"progress": {"event": "crafted", "match": {"sequence": 4}}},
        {"prerequisites": [{"path": ["quest_log", QUEST], "op": "equals"}]},
        {"max_unproven_attempts": True},
    ):
        with pytest.raises(ValueError, match="invalid intention"):
            parse_intention({**quest_intention(), **change})
    with pytest.raises(ValueError, match="different character"):
        IntentionStore(path, "elsewhere")
    with pytest.raises(ValueError, match="another character"):
        store.replace(quest_intention(), observation(character={"guid": "elsewhere"}))
    assert store.observe(observation()) is None
