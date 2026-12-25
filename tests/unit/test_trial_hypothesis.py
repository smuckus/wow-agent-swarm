import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.client.client import ClientError
from wowswarm.client.journal import Journal
from wowswarm.client.objects import UNIT_FLAG_IN_COMBAT
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import ModelReply
from wowswarm.player import PlayerAPI
from wowswarm.runtime import Skill, SkillLibrary, SkillRef
from wowswarm.runtime import hypothesis as hypothesis_runtime
from wowswarm.runtime.authoring import validate_definition
from wowswarm.runtime.hypothesis import (
    assess_hypothesis,
    capture_sustained_escape,
    comparable,
    observe_trial,
    validate_hypothesis,
)
from wowswarm.runtime.skill_workspace import SkillWorkspace

HYPOTHESIS = {
    "claim": "Confirm a nearby target with less movement.",
    "evidence": {"kind": "target_nearby", "input": "target", "within_yards": 25},
    "metric": "displacement_yards",
    "minimum_improvement": 5,
}
INPUTS = {"target": "Deputy Willem"}


def measurement(displacement, *, origin=None, target_distance=15):
    target = {"guid": "0x1234", "name": "Deputy Willem", "distance": 15}
    return {
        "map": 0,
        "level": 1,
        "origin": origin or [10, 20, 30],
        "in_combat": False,
        "start_health": 1,
        "start_mana": 0,
        "start_rage": 0,
        "alive": True,
        "status": "done",
        "metrics": {"displacement_yards": displacement, "elapsed_seconds": 1, "health_lost": 0},
        "targets": {"target": {"before": target, "after": {**target, "distance": target_distance}}},
        "events": [],
    }


def test_hypothesis_requires_observable_evidence_beyond_return_status():
    inputs = {"target": {"type": "string"}}
    validate_hypothesis(HYPOTHESIS, inputs)
    with pytest.raises(ValueError, match="must name a public input"):
        validate_hypothesis(HYPOTHESIS, {})
    weaker = assess_hypothesis(
        HYPOTHESIS,
        INPUTS,
        measurement(0, target_distance=40),
        measurement(20),
    )
    assert weaker["verdict"] == "missing_candidate_evidence"
    even = assess_hypothesis(HYPOTHESIS, INPUTS, measurement(17), measurement(20))
    assert even["verdict"] == "not_improved" and even["improvement"] == 3


def test_trial_compares_against_matching_starter_and_records_the_judgment(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {"search": lambda _: Skill("search", None)})
    starter = SkillRef("search", "43")
    library.save(starter, "search", input_schema={"target": {"type": "string", "required": True}})
    definition = {
        "name": "search",
        "description": "Confirm the requested target.",
        "input_schema": {},
        "hypothesis": HYPOTHESIS,
        "body": [
            {
                "call": {
                    "skill": "search",
                    "inputs": {"target": {"get": ["inputs", "target"]}},
                }
            }
        ],
    }
    trial = SkillWorkspace(tmp_path / "skills.git", library).prepare(
        [definition],
        "search",
        "search-episode.json",
    )
    library.publish_workspace(trial.programs, trial.entry, episode="search-episode.json")
    assert library.authored_definition(trial.entry)["hypothesis"] == HYPOTHESIS
    library.record_observation(starter, "starter-a", INPUTS, measurement(16))
    library.record_observation(
        starter,
        "different-input",
        {"target": "Someone else"},
        measurement(2),
    )
    library.record_observation(
        starter,
        "different-position",
        INPUTS,
        measurement(1, origin=[1, 2, 3]),
    )
    library.record_observation(trial.entry, "wrong-revision", INPUTS, measurement(1))
    unmatched = library.compare_trial(
        trial.entry,
        HYPOTHESIS,
        INPUTS,
        measurement(0, origin=[50, 20, 30]),
    )
    assert unmatched["verdict"] == "no_comparable_starter"
    assessment = library.compare_trial(trial.entry, HYPOTHESIS, INPUTS, measurement(0))
    assert assessment["starter_attempt"] == "starter-a"
    assert assessment["verdict"] == "improved" and assessment["improvement"] == 16
    assert (
        library.assess_trial(
            trial.entry,
            "candidate",
            died=False,
            proof=assessment,
            assessment=assessment,
        )
        == "accepted"
    )
    assert library.latest_assessment(trial.entry) == assessment


def test_read_only_candidate_has_to_prove_its_effect_in_the_sandbox(tmp_path):
    from wowswarm.runtime.learning import _validate_candidate

    library = SkillLibrary(tmp_path / "skills.sqlite", {})
    ref = SkillRef("search", "authored-example")
    program = {
        "name": "search",
        "description": "Confirm a visible target.",
        "hypothesis": HYPOTHESIS,
        "input_schema": {"target": {"type": "string", "required": True}},
        "body": [{"return": {"status": "done", "reason": "Target located."}}],
    }
    episode = {
        "attempts": [{"args": INPUTS}],
        "observations_before_action": {
            "nearby": [
                {"name": "Deputy Willem", "guid": "0x1234", "distance": 15, "alive": True},
            ]
        },
    }

    def validate():
        return asyncio.run(
            _validate_candidate(
                library,
                {ref: program},
                ref,
                episode,
                edited_skills={"search"},
            )
        )

    assert validate() == {"result": "done", "calls": []}
    episode["observations_before_action"]["nearby"][0]["distance"] = 26
    with pytest.raises(ValueError, match="did not prove its declared read-only effect"):
        validate()


ESCAPE_HYPOTHESIS = {
    "claim": "Leave combat alive and remain clear.",
    "evidence": {"kind": "sustained_escape"},
    "metric": "completion",
    "minimum_improvement": 1,
}

RETREAT_DRAFT = {
    "name": "retreat",
    "description": "Disengage and verify survival.",
    "input_schema": {},
    "hypothesis": ESCAPE_HYPOTHESIS,
    "body": [{"call": {"skill": "retreat", "inputs": {}}}],
}


def combat_snapshot(
    attacker_guid="0x01", *, in_combat=True, attacker_entry=6, attacker_distance=7, health=90
):
    return {
        "character": {
            "guid": "0xAA",
            "alive": True,
            "in_combat": in_combat,
            "class": "warrior",
            "level": 1,
            "health": health,
            "max_health": 100,
            "map_id": 0,
            "position": {"x": 10, "y": 0, "z": 0},
        },
        "nearby": [
            {
                "guid": attacker_guid,
                "type": "creature",
                "entry": attacker_entry,
                "name": "Kobold",
                "level": 1,
                "health": 50,
                "max_health": 50,
                "alive": True,
                "target": "0xAA" if in_combat else None,
                "in_combat": in_combat,
                "distance": attacker_distance,
                "position": {"x": 10 + attacker_distance, "y": 0, "z": 0},
                "static_faction_reaction": "hostile",
            }
        ],
        "quest_log": {},
        "quests": {},
        "dialog": None,
        "spellbook": [],
        "inventory": [],
    }


def snapshot_target(snapshot, guid):
    return next((row for row in snapshot["nearby"] if row["guid"] == guid), None)


def combat_measurement(start, *, escape, args=None, events=(), after=None):
    return observe_trial(
        start,
        after or start,
        args or {},
        list(events),
        3,
        snapshot_target,
        status="done",
        escape={"outcome": escape, "clear_seconds": 5 if escape == "sustained" else None},
    )


def test_fight_compares_across_equivalent_creature_guids_with_each_runs_original_event():
    first_args, second_args = {"target": "0x01"}, {"target": "0x02"}
    first = combat_measurement(combat_snapshot(), escape="in_combat", args=first_args)
    second = combat_measurement(
        combat_snapshot("0x02"),
        escape="in_combat",
        args=second_args,
        events=[{"kind": "spell_damage", "attacker": "0xAA", "target": "0x02", "spell": 9}],
    )
    assert comparable(
        first,
        second,
        "target",
        starter_inputs=first_args,
        candidate_inputs=second_args,
        combat=True,
    )
    assert not comparable(
        first,
        combat_measurement(
            combat_snapshot("0x02", attacker_entry=7), escape="in_combat", args=second_args
        ),
        "target",
        starter_inputs=first_args,
        candidate_inputs=second_args,
        combat=True,
    )
    assert not comparable(
        first,
        combat_measurement(
            combat_snapshot("0x02", health=70), escape="in_combat", args=second_args
        ),
        "target",
        starter_inputs=first_args,
        candidate_inputs=second_args,
        combat=True,
    )
    first_with_damage = {
        **first,
        "events": [{"kind": "spell_damage", "target": "0x01", "spell": 9}],
    }
    hypothesis = {
        **ESCAPE_HYPOTHESIS,
        "evidence": {
            "kind": "event",
            "input": "target",
            "event": "spell_damage",
            "field": "target",
        },
    }
    result = assess_hypothesis(
        hypothesis,
        second_args,
        second,
        first_with_damage,
        baseline_inputs=first_args,
    )
    assert result["verdict"] == "not_improved"
    assert result["starter_evidence"]["target"] == "0x01"
    assert result["candidate_evidence"]["target"] == "0x02"


def test_sustained_escape_expires_immediately_on_a_transient_reengagement(monkeypatch):
    async def scenario():
        journal = Journal()
        before = combat_snapshot()
        after = combat_snapshot(in_combat=False)
        player = PlayerAPI(SimpleNamespace(journal=journal))
        player.snapshot = lambda **_: after

        monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 60)
        watch = asyncio.create_task(capture_sustained_escape(player, before, after))
        await asyncio.sleep(0)
        with journal.packet("SMSG_UPDATE_OBJECT"):
            journal.record("unit_changed", guid="0xAA", flags=UNIT_FLAG_IN_COMBAT, health=90)
            journal.record("unit_changed", guid="0xAA", flags=0, health=90)
        outcome = await asyncio.wait_for(watch, timeout=0.5)
        assert outcome["outcome"] == "reengaged"

    asyncio.run(scenario())


def test_sustained_escape_marks_a_disconnected_witness_as_unavailable(monkeypatch):
    async def scenario():
        async def disconnected():
            raise ClientError("connection closed")

        journal = Journal()
        before = combat_snapshot()
        after = combat_snapshot(in_combat=False)
        player = PlayerAPI(SimpleNamespace(journal=journal))
        player.refresh_snapshot = disconnected
        monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 0)
        result = await capture_sustained_escape(player, before, after)
        assert result["outcome"] == "unavailable"
        assert await capture_sustained_escape(player, after, after) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("starter_outcome", "candidate_clears", "attempts", "status", "verdict"),
    [
        ("in_combat", True, 1, "accepted", "improved"),
        ("sustained", False, 1, "rejected", "regressed"),
        (None, False, 3, "insufficient_evidence", "no_comparable_starter"),
    ],
)
def test_planner_runs_same_name_retreat_trial(
    tmp_path, monkeypatch, starter_outcome, candidate_clears, attempts, status, verdict
):
    async def scenario():
        journal = Journal()
        in_combat = True
        move_calls = []

        async def sync():
            pass

        async def stop_attack():
            return {"result": "stopped"}

        async def move_to(*coords, **_):
            nonlocal in_combat
            move_calls.append(coords)
            if candidate_clears:
                in_combat = False
                with journal.packet("SMSG_UPDATE_OBJECT"):
                    journal.record("unit_changed", guid="0xAA", flags=0, health=90)
            return {"result": "arrived"}

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=sync,
                stop_attack=stop_attack,
                move_to=move_to,
            )
        )
        player.snapshot = lambda **_: {
            **combat_snapshot("0x02", in_combat=in_combat),
            "journal_id": journal.id,
            "state_version": journal.state_version,
            "event_sequence": journal.sequence,
        }

        class Backend:
            candidates = 0

            async def complete(self, _messages, **_):
                if self.candidates == attempts:
                    return ModelReply('{"action":"finish"}')
                self.candidates += 1
                return ModelReply('{"action":"retreat"}')

        monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 0.01)
        baseline = QuestBaseline(player, Backend(), lambda _: 1, tmp_path, "Escape the encounter")
        workspace = SkillWorkspace(tmp_path / "skills.git", baseline.library)
        trial = workspace.prepare([RETREAT_DRAFT], "retreat", "retreat-episode.json")
        assert baseline.library.starter_card("retreat").inputs == {}
        baseline.library.publish_workspace(
            trial.programs, trial.entry, episode="retreat-episode.json"
        )
        if starter_outcome:
            baseline.library.record_observation(
                baseline.library.starter_card("retreat").ref,
                "starter",
                {},
                combat_measurement(combat_snapshot(), escape=starter_outcome),
            )
        await baseline.run(max_decisions=attempts + 3)

        assert move_calls
        assert baseline.library.trial_status(trial.entry) == status
        assert baseline.library.latest_assessment(trial.entry)["verdict"] == verdict
        assert baseline.library.selection_blocked(trial.entry) is (status != "accepted")
        failures = list((tmp_path / "episodes").glob("*-trial_failed.json"))
        assert bool(failures) is (status == "rejected")
        assert baseline.library.latest("retreat").ref == (
            trial.entry if status == "accepted" else baseline.library.starter_card("retreat").ref
        )

    asyncio.run(scenario())


def test_author_rejects_watch_for_an_unknown_event():
    draft = {
        **RETREAT_DRAFT,
        "body": [
            {
                "call": {"skill": "retreat", "inputs": {}},
                "watch": {
                    "events": ["combat_start"],
                    "when": True,
                    "then": [{"return": {"status": "done", "reason": "Observed combat"}}],
                },
            }
        ],
    }
    with pytest.raises(ValueError, match=r"watch.events contains unknown events.*combat_start"):
        validate_definition(draft)
    draft["body"][0]["watch"]["events"] = ["attack_started"]
    validate_definition(draft)


def _fight_pair(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {"fight": lambda _: Skill("fight", None)})
    starter = SkillRef("fight", "46")
    library.save(starter, "fight", input_schema={"target": {"type": "string", "required": True}})
    definition = {
        "name": "fight",
        "description": "Finish the current enemy.",
        "input_schema": {},
        "hypothesis": {**HYPOTHESIS, "metric": "completion", "minimum_improvement": 1},
        "body": [{"call": {"skill": "fight", "inputs": {"target": {"get": ["inputs", "target"]}}}}],
    }
    workspace = SkillWorkspace(tmp_path / "skills.git", library)
    with pytest.raises(ValueError, match="target_defeated"):
        workspace.prepare([definition], "fight", "fight-test")
    hypothesis = definition["hypothesis"]
    hypothesis["evidence"] = {
        "kind": "event",
        "input": "target",
        "event": "target_defeated",
        "field": "target",
    }
    trial = workspace.prepare([definition], "fight", "fight-test")
    library.publish_workspace(trial.programs, trial.entry, episode="fight-test")
    args = {"target": "0x01"}
    starter_sample = combat_measurement(combat_snapshot(), escape="in_combat", args=args)
    library.record_observation(starter, "live", args, starter_sample)
    library.record_observation(
        starter, "unobserved", args, {**starter_sample, "defeat_known": False}
    )
    return library, trial.entry, hypothesis


def test_fight_requires_exact_opponent_defeat_even_if_spell_hits(tmp_path):
    library, ref, hypothesis = _fight_pair(tmp_path)
    args = {"target": "0x02"}
    hit = {
        "kind": "spell_damage",
        "target": "0x02",
        "damage": 16,
        "attacker": "0xAA",
        "event_source": "SMSG_SPELLNONMELEEDAMAGELOG",
    }
    death = {
        "kind": "unit_changed",
        "guid": "0x02",
        "health": 0,
        "event_source": "SMSG_UPDATE_OBJECT",
        "sequence": 19,
    }
    cast = {**hypothesis, "evidence": {**hypothesis["evidence"], "event": "spell_damage"}}

    def evaluate(events, proof=hypothesis):
        measurement = combat_measurement(
            combat_snapshot("0x02"), escape="in_combat", args=args, events=events
        )
        return library.compare_trial(ref, proof, args, measurement)

    assert evaluate([hit], cast)["verdict"] == "fight_outcome_unverified"
    for events in (
        [hit],
        [hit, {**death, "guid": "0x01"}],
        [death],
        [{**hit, "attacker": "0xAB"}, death],
        [hit, {**death, "event_source": "client"}],
        [{"kind": "target_defeated", "target": "0x02"}],
    ):
        result = evaluate(events)
        assert result["verdict"] == "missing_candidate_evidence"
    won = evaluate([hit, death])
    assert won["verdict"] == "improved" and won["starter_attempt"] == "live"
    assert won["candidate_defeat"] == {"kind": "target_defeated", "target": "0x02", "sequence": 19}
    assert evaluate([hit, death], cast)["verdict"] == "improved"


def test_reopen_preserves_legacy_fight_trace_but_retires_proximity_only_promotion(tmp_path):
    library, ref, _ = _fight_pair(tmp_path)
    comparison = {"verdict": "improved", "candidate_evidence": {"distance": 0.2, "guid": "0x02"}}
    proof = {"kind": "hypothesis_verified", **comparison}
    assert (
        library.assess_trial(ref, "legacy", died=False, proof=proof, assessment=comparison)
        == "accepted"
    )
    restored = SkillLibrary(tmp_path / "skills.sqlite", {"fight": lambda _: Skill("fight", None)})
    assert restored.trial_status(ref) == "insufficient_evidence"
    assert restored.latest_assessment(ref) == comparison
    assert restored.latest("fight").ref.revision == "46"
