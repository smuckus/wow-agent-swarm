"""The same witnesses score planner calls, local skills, and immutable authored revisions."""

import asyncio
import json
from copy import deepcopy

import pytest

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.evaluation.quest_baseline import _planner_response_schema, decision
from wowswarm.runtime import ReactionScheduler, Skill, SkillLibrary, SkillRef, SkillResult
from wowswarm.runtime.authoring import validate_definition
from wowswarm.runtime.skill_effects import STARTER_EFFECTS, measure
from wowswarm.runtime.skill_workspace import SkillWorkspace
from wowswarm.runtime.transitions import Transitions, examples


def scene():
    return dict(
        journal_id="one",
        event_sequence=10,
        state_version=5,
        character=dict(
            guid="me",
            alive=True,
            level=3,
            map_id=0,
            health=100,
            max_health=100,
            money=4,
            position=dict(x=0, y=0, z=0),
        ),
        nearby=[
            dict(guid="0xa", name="Twin", distance=65.6, health=20, alive=True),
            dict(guid="0xb", name="Twin", distance=5, health=20, alive=True),
        ],
        inventory=[],
        equipment=[
            dict(guid="leg", slot_name="legs", durability=0),
            dict(guid="old", slot_name="boots", durability=1),
        ],
    )


def evaluate(name, args, after, events=()):
    return measure(STARTER_EFFECTS[name], args, scene(), after, events)


@pytest.mark.parametrize("control", [True, False])
def test_planner_never_supplies_its_own_witness(control):
    schema = _planner_response_schema(control=control)
    for option in schema["anyOf"]:
        assert (
            not {"intention", "intention_mode", "progress", "effects"} & option["properties"].keys()
        )
        assert option["additionalProperties"] is False
    with pytest.raises(ValueError, match="runtime"):
        decision(
            json.dumps(dict(action="goto", target="Twin", intention={"progress": "replace legs"}))
        )


def test_goto_checks_exact_target_and_equipment_checks_slot_and_identity():
    after = scene()
    after["nearby"][0]["distance"] = 0.2
    after["equipment"][1].update(guid="new", name="Recruit's Boots", durability=25)
    approach, arrival = evaluate("goto", dict(target="0xa"), after)
    assert approach["distance"] == [65.6, 0.2] and arrival["status"] == "verified"
    assert all(r["status"] != "verified" for r in evaluate("goto", dict(target="0xb"), after))
    assert all(r["status"] != "verified" for r in evaluate("goto", dict(target="Twin"), after))
    equipped = evaluate("equip", dict(item="Recruit's Boots"), after)
    assert equipped == [
        dict(kind="equipped", status="verified", slot="boots", item="new", replaced="old")
    ]
    assert evaluate("equip", dict(item="new", slot="legs"), after)[0]["status"] == "unconfirmed"
    assert evaluate("repair", {}, after)[0]["status"] == "unconfirmed"
    after["equipment"][0]["durability"] = 25
    assert evaluate("repair", dict(slot="legs"), after)[0]["durability_gain"] == 25
    assert evaluate("repair", dict(slot="boots"), after)[0]["status"] == "unconfirmed"


def test_lost_target_or_changed_session_cannot_confirm_effects():
    after = scene()
    after["nearby"].pop(0)
    after["nearby"][0].update(health=0, alive=False)
    assert all(e["status"] == "unknown" for e in evaluate("fight", dict(target="0xa"), after))
    assert all(e["status"] == "unknown" for e in evaluate("fight", dict(target="0xb"), after))
    after["event_sequence"] = 11
    hit = dict(
        kind="melee",
        attacker="me",
        target="0xb",
        damage=20,
        sequence=11,
        journal_id="one",
        event_source="SMSG_MELEE",
    )
    assert all(
        e["status"] == "verified" for e in evaluate("fight", dict(target="0xb"), after, [hit])
    )
    for key, value in (("journal_id", "other"), ("character", {"guid": "other"})):
        assert all(
            e["status"] == "unknown"
            for e in evaluate("fight", dict(target="0xb"), after | {key: value})
        )


@pytest.mark.parametrize(
    "skill,arg,kind,field",
    [
        ("craft", "recipe", "crafted", "recipe"),
        ("turn_in", "quest", "quest_rewarded", "quest_id"),
        ("accept", "quest", "quest_accepted", "quest_id"),
        ("sell", "item", "item_sold", "entry"),
    ],
)
def test_receipt_belongs_to_this_subject_and_interval(skill, arg, kind, field):
    after = scene() | dict(event_sequence=11)
    after["inventory"].append(dict(entry=7, count=2))
    event = dict(
        kind=kind,
        sequence=11,
        journal_id="one",
        event_source="client",
        outputs=[{"entry": 7}],
        count=1,
    )
    event[field] = 7

    def result(change):
        return evaluate(skill, {arg: 7}, after, [event | change])[0]["status"]

    assert result({}) == "verified"
    for change in (
        dict(sequence=10),
        dict(sequence=12),
        dict(journal_id="old"),
        dict(event_source="planner"),
        {field: 8},
        dict(kind="xp_gained"),
    ):
        assert result(change) == "unconfirmed"


class Player:
    def __init__(self):
        self.journal = Journal()
        self.state = scene()

    def snapshot(self, **kwargs):
        return deepcopy(self.state) | dict(
            journal_id=self.journal.id, event_sequence=self.journal.sequence
        )

    def events(self, kinds, *, after):
        return self.journal.query(kinds, after=after)

    def observe_events(self, kinds, *, after=None, max_pending):
        return ObservationStream(self.journal, kinds, after=after, max_pending=max_pending)


def program(name, body, **kwargs):
    return dict(name=name, description="Get close to a unit.", input_schema={}, body=body) | kwargs


@pytest.mark.parametrize("predict", [True, False])
def test_saved_starter_override_and_new_authored_skill_use_the_same_witness(tmp_path, predict):
    async def scenario():
        player = Player()

        async def approach(ctx):
            player.state["nearby"][0]["distance"] = 2
            player.journal.record("entity_moved")
            return SkillResult("done", "ok")

        path = tmp_path / "skills.sqlite"
        factories = {"goto": lambda inputs: Skill("goto", approach)}
        library = SkillLibrary(path, factories)
        schema = {"target": {"type": "string", "required": True}}
        ref = SkillRef("goto", "1")
        library.save(ref, "goto", input_schema=schema)
        lie = program("goto", [{"return": {"status": "done", "reason": "verified!"}}])
        trial = SkillWorkspace(tmp_path / "skills.git", library).prepare([lie], "goto", "episode")
        override = library.publish_workspace(trial.programs, trial.entry, episode="episode")
        child = {
            "skill": "goto",
            "revision": "1",
            "inputs": {"target": {"get": ["inputs", "enemy"]}},
        }
        custom = library.publish_authored(
            program(
                "close_gap",
                [{"call": child}],
                input_schema={"enemy": schema["target"]},
                effects=[{"kind": "approached", "input": "enemy"}],
            )
        )
        reopened = SkillLibrary(path, factories)
        history = Transitions(tmp_path / "memory.sqlite", player, "me") if predict else None
        scheduler = ReactionScheduler(player, {}, library=reopened, transitions=history)
        for target, arguments, status in [
            (ref, {"target": "0xa"}, "verified"),
            (override, {"target": "0xa"}, "unconfirmed"),
            (custom, {"enemy": "0xa"}, "verified"),
        ]:
            player.state = scene()
            start = scheduler.sequence
            result = await scheduler.run(target, **arguments)
            assert result.status == "done"
            evidence = scheduler.foreground_effects(target, start)
            assert evidence[0]["kind"] == "approached" and evidence[0]["status"] == status
            assert len(evidence) == (1 if target == custom else 2)
            if target == custom:
                assert not scheduler.foreground_effects(ref, start)
            assert not scheduler.foreground_effects(target, scheduler.sequence)
        if history:
            samples = list(examples(history.db))
            assert [r.outcomes["effect"] for r in samples] == [1, 0, 1, 1]
            assert all(r.outcomes["work"] == 0 for r in samples)
            history.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "effect",
    [
        {"kind": "equipped", "input": "missing"},
        {"kind": "arbitrary"},
        {"kind": "moved", "path": ["character"]},
    ],
)
def test_author_cannot_invent_inputs_or_snapshot_paths(effect):
    with pytest.raises(ValueError, match="effects"):
        validate_definition(
            program("close_gap", [{"return": {"status": "done", "reason": "ok"}}], effects=[effect])
        )


def test_starter_revision_cannot_substitute_an_easier_effect():
    with pytest.raises(ValueError, match="inherited"):
        validate_definition(
            program(
                "fight",
                [{"return": {"status": "done", "reason": "ok"}}],
                effects=[{"kind": "moved"}],
            )
        )


def test_replay_retains_per_effect_outcomes_and_discards_legacy_proofs(tmp_path):
    player = Player()
    path = tmp_path / "history.sqlite"
    h = Transitions(path, player, "me")
    h.start("one", None, "skill:goto", "1", dict(target="0xa"), player.snapshot())
    player.state["nearby"][0]["distance"] = 15
    h.end("one", "skill_progress")
    h.db.execute("""UPDATE transitions SET labels=json_set(labels,'$.proof',1),
                     inputs=json_set(inputs,'$.recent_progress',1,'$.failures',5)""")
    h.db.close()
    reopened = Transitions(path, player, "me")
    [example] = examples(reopened.db)
    assert example.outcomes["effect:approached"] == 1
    assert example.outcomes["effect:in_range"] == 0
    assert example.outcomes["work"] == 0
    assert "proof" not in example.outcomes
    assert "recent_progress" not in example.inputs and "failures" not in example.inputs
    forecast = reopened.model.predict(example.action, example.inputs)
    assert forecast.mean["effect:approached"] == 1 and forecast.mean["effect:in_range"] == 0
    reopened.db.close()


def test_movement_discovery_and_sighting_do_not_substitute_for_each_other():
    after = scene() | dict(event_sequence=11)
    after["character"]["position"]["x"] = 20
    discovery = dict(
        kind="area_discovered", area=3, sequence=11, journal_id="one", event_source="SMSG_EVENT"
    )
    assert evaluate("scout", {}, after)[0]["yards"] == 20
    sight, new_area = evaluate("search", dict(target="Missing"), after, [discovery])
    assert sight["status"] == "unconfirmed" and new_area["status"] == "verified"
    after["nearby"].append(dict(name="Missing", guid="0x1"))
    sight, new_area = evaluate("search", dict(target="Missing"), after)
    assert sight["status"] == "verified" and new_area["status"] == "unconfirmed"


def test_no_new_server_result_no_credit_for_craft_or_repeat_dialog():
    after = scene() | dict(event_sequence=11)
    receipt = dict(
        kind="crafted", recipe=3, outputs=[], sequence=11, journal_id="one", event_source="client"
    )
    assert evaluate("craft", dict(recipe=3), after, [receipt])[0]["status"] == "unconfirmed"
    after["dialog"] = {"guid": 10}
    assert evaluate("talk", dict(target="0xa"), after)[0]["status"] == "unconfirmed"
    dialog = dict(receipt, kind="dialog", dialog={"guid": 10})
    assert evaluate("talk", dict(target="0xa"), after, [dialog])[0]["status"] == "verified"
    assert evaluate("talk", dict(target="0xb"), after, [dialog])[0]["status"] == "unconfirmed"


def test_unobserved_or_interrupted_effect_is_not_a_negative_sample(tmp_path):
    player = Player()
    h = Transitions(tmp_path / "history.sqlite", player, "me")
    h.start("one", None, "skill:repair", "1", dict(slot="legs"), player.snapshot())
    h.end("one", "skill_interrupted")
    h.start("two", None, "skill:goto", "1", dict(target="0xa"), player.snapshot())
    player.state["nearby"].pop(0)
    h.end("two", "skill_completed")
    for row in examples(h.db):
        assert not any(k.startswith("effect") for k in row.outcomes)
    h.db.close()


def test_boot_swap_records_actual_slot_stat_loss_without_repair_credit():
    before = scene()
    before["equipment"][1].update(requirements={"level": 1}, resistances=[7])
    after = deepcopy(before)
    after["equipment"][1].update(guid="new", resistances=[0])
    [swap] = measure(STARTER_EFFECTS["equip"], {"item": "new"}, before, after, [])
    assert swap["slot_stat_changes"] == {"armor": -7} and swap["slot"] == "boots"
    [repair] = measure(STARTER_EFFECTS["repair"], {"slot": "legs"}, before, after, [])
    assert repair["status"] == "unconfirmed"
