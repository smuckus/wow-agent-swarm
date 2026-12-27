import pytest

from wowswarm.evaluation.encounter_script import PHASES
from wowswarm.evaluation.skill_lab import SkillLab
from wowswarm.evaluation.skill_review import TOWN


@pytest.fixture
def lab():
    sources = {name: f"def {name}(s): return 'done'" for name in TOWN + PHASES}
    sources["combat"] = "def combat(s): return 'basic'"
    raw = dict(spellbook=[], talents={"class": "priest"})

    def activity(power, after):
        start = dict(hp=90, max_hp=100, power=power, max_power=100, buffs=[])
        action = dict(before=start, command="done", ready=["done", "wait", "drink"])
        return dict(skill="recover", start=start, end=dict(start, power=after), actions=[action])

    return SkillLab(sources, raw, [[activity(5, 90), activity(5, 9)], [activity(5, 11)]])


def test_prediction_excludes_entire_query_and_abstains_on_unseen_commands(lab):
    result = lab.predict_outcome(1, 1, "done")
    assert result["other_examples"] == 2
    assert result["mean"]["power_delta"] == 5
    assert result["stddev"]["power_delta"] == 1
    assert lab.predict_outcome(1, 1, "drink")["weighted_support"] == 0
    with pytest.raises(ValueError, match="Unavailable"):
        lab.predict_outcome(1, 1, "cast")
    for event, step in [(0, 1), (1, -1), (4, 1), (1, 2)]:
        with pytest.raises(ValueError):
            lab.predict_outcome(event, step, "done")


def test_iterate_then_freeze_previous_draft(lab):
    bad = lab.edit_skill("recover", "def recover(s): return 'wait' if s.hp<0.5 else 'done'")
    assert not bad["changed"]
    with pytest.raises(ValueError, match="claimed change"):
        lab.submit_for_trial(1, 1, 1, "wait", "why", "result")
    good = lab.call(
        {
            "tool": "edit_skill",
            "skill": "recover",
            "source": "def recover(s): return 'drink' if 'drink' in s.ready else 'done'",
        }
    )
    assert good["changed"] == 3
    assert lab.replay_revision(2, [2])["decisions"] == 1
    same = lab.edit_skill("recover", lab.sources["recover"])
    assert same["identical_code"] and same["changed"] == 0
    assert lab.compare_revisions(1, 2)["different_commands"] == 3
    assert lab.compare_revisions(1, 3)["different_commands"] == 0
    with pytest.raises(ValueError, match="Unavailable"):
        lab.submit_for_trial(2, 1, 1, "other", "why", "result")
    with pytest.raises(ValueError, match="claimed change"):
        lab.submit_for_trial(2, 1, 1, "wait", "why", "result")
    assert lab.call(
        dict(
            tool="submit_for_trial",
            draft=2,
            event=1,
            step=1,
            command="drink",
            hypothesis="test",
            measure="test",
        )
    )["accepted"]
    assert lab.selected is lab.drafts[2]
    assert lab.sources["recover"] == "def recover(s): return 'done'"
    with pytest.raises(ValueError, match="frozen"):
        lab.call({"tool": "edit_skill"})


def test_invalid_drafts_cannot_escape_or_replace_another_skill(lab):
    for code in [
        "def combat(s): return 'basic'",
        "def recover(s): return open('file')",
        "def recover(s): return s.client",
        "def recover(s): return 'unavailable'",
    ]:
        with pytest.raises(ValueError):
            lab.edit_skill("recover", code)
    assert not lab.drafts
    with pytest.raises(KeyError):
        lab.call(dict(tool="__class__"))


def test_model_session_rejects_noop_and_saves_verified_edit_only(lab, tmp_path):
    import json
    import runpy
    from pathlib import Path

    run = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))["run"]
    for event in lab.events:
        event.update(target="x", seconds=1, result="done")
    submission = dict(
        tool="submit_for_trial", event=1, step=1, command="drink", hypothesis="try", measure="delta"
    )
    requests = iter(
        [
            dict(tool="edit_skill", skill="recover", source=lab.sources["recover"]),
            dict(submission, draft=1),
            dict(
                tool="edit_skill",
                skill="recover",
                source="def recover(s): return 'drink' if 'drink' in s.ready else 'done'",
            ),
            dict(submission, draft=2),
        ]
    )

    def ask(messages):
        cmd = next(requests)
        if cmd.get("draft") == 1:
            assert json.loads(messages[-1]["content"])["result"]["changed"] == 0
        if len(messages) == 6:
            assert "error" in json.loads(messages[-1]["content"])["result"]
        return dict(message=dict(content=json.dumps(cmd)), prompt_eval_count=50)

    path = tmp_path / "result"
    run(lab, path, ask)
    assert json.loads((path / "submission.json").read_text()) == dict(submission, draft=2)
    assert (path / "Shadow.candidate.txt").read_text() == lab.selected.field
    assert len(list(path.glob("turn-*.json"))) == 4
    with pytest.raises(FileExistsError):
        run(lab, path, ask)

    def replay(destination):
        restored = SkillLab(lab.sources, lab.raw, lab.sessions)
        run(restored, destination, lambda _: pytest.fail("unexpected inference"), resume_from=path)
        return restored

    assert replay(tmp_path / "replay").selected == lab.selected
    final_turn = path / "turn-04.json"
    saved_response = json.loads(final_turn.read_text())["response"]
    final_turn.unlink()
    restored = SkillLab(lab.sources, lab.raw, lab.sessions)

    def finish(messages):
        assert len(messages) == 8
        return saved_response

    run(restored, tmp_path / "resumed", finish, resume_from=path)
    assert restored.selected == lab.selected

    first_turn = path / "turn-01.json"
    modified = json.loads(first_turn.read_text())
    modified["receipt"] = {"modified": True}
    first_turn.write_text(json.dumps(modified))
    with pytest.raises(ValueError, match="receipt changed"):
        replay(tmp_path / "bad-receipt")
    (path / "initial.json").write_text("[]")
    with pytest.raises(ValueError, match="different prompt"):
        replay(tmp_path / "bad-history")


@pytest.mark.parametrize("build, other", [("Shadow", "Frost"), ("Frost", "Shadow")])
def test_field_retry_loads_only_verified_trials_of_the_submission(tmp_path, build, other):
    import hashlib
    import json
    import runpy
    from pathlib import Path

    load = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))[
        "trial_history"
    ]
    proposal = dict(hypothesis="prediction", measure="outcome")
    (tmp_path / "submission.json").write_text(json.dumps(dict(proposal, event=99)))
    (tmp_path / f"{build}.candidate.txt").write_bytes(b"submitted code")
    digest = tmp_path / "digest"
    digest.write_text(hashlib.sha256(b"submitted code").hexdigest() + "  old/path")
    log = tmp_path / "pytest.log"
    log.write_text("1 passed in 5s")
    field = tmp_path / f"{build}.cycle.json"
    row = dict(
        prepare=dict(actions=[dict(before={})], end={}, status="done", seconds=1),
        number=1,
        external_hits=[],
    )
    field.write_text(json.dumps(dict(rounds=[row])))
    sessions, previous = load(tmp_path, [tmp_path], build)
    assert previous == proposal
    assert sessions[0][0]["skill"] == "prepare"
    field.write_text(json.dumps(dict(tree=other, rounds=[row])))
    with pytest.raises(ValueError, match="Wrong build"):
        load(tmp_path, [tmp_path], build)
    field.write_text(json.dumps(dict(tree=build, rounds=[row])))
    log.write_text("1 failed")
    with pytest.raises(ValueError, match="Invalid trial"):
        load(tmp_path, [tmp_path], build)
    log.write_text("1 passed in 5s")
    row["external_hits"].append({"damage": 5})
    field.write_text(json.dumps(dict(rounds=[row])))
    with pytest.raises(ValueError, match="Invalid trial"):
        load(tmp_path, [tmp_path], build)
    digest.write_text("unrelated")
    with pytest.raises(ValueError, match="different program"):
        load(tmp_path, [tmp_path], build)


def test_type_error_reaches_reviewer_before_any_draft_is_saved(lab, tmp_path):
    import json
    import runpy
    from pathlib import Path

    run = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))["run"]
    for event in lab.events:
        event.update(target="x", seconds=1, result="done")
    script = """def recover(s):
    if s.power < 1.0 and Action.DRINK in s.ready:
        return Action.DRINK
    return Action.DONE"""

    def ask(messages):
        if len(messages) == 2:
            cmd = dict(tool="edit_skill", skill="recover", source=script)
        elif len(messages) == 4:
            error = json.loads(messages[-1]["content"])["result"]["error"]
            assert "recover line 2" in error and "s.power < 1.0" in error
            assert "s.power_fraction" in error and "s.power_points" in error
            assert not lab.drafts
            cmd = dict(
                tool="edit_skill",
                skill="recover",
                source=script.replace("s.power", "s.power_fraction"),
            )
        else:
            assert len(messages) == 6
            assert json.loads(messages[-1]["content"])["result"]["changed"] == 3
            cmd = dict(
                tool="submit_for_trial",
                draft=1,
                event=1,
                step=1,
                command="drink",
                hypothesis="restore spent resource",
                measure="next observation",
            )
        return dict(message=dict(content=json.dumps(cmd)), prompt_eval_count=50)

    path = tmp_path / "result"
    run(lab, path, ask)
    assert "power_fraction" in (path / "Shadow.candidate.txt").read_text()
    assert list(lab.drafts) == [1]


def test_continue_at_first_new_rejection_only(lab, tmp_path):
    import json
    import runpy
    from pathlib import Path

    driver = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))
    for event in lab.events:
        event.update(target="x", seconds=1, result="done")
    history = lab.overview()
    history["implementations"]["recover"]["api"] = "old description"
    saved = [
        dict(role="system", content=driver["PROMPT"]),
        dict(role="user", content=json.dumps(history)),
    ]
    old = tmp_path / "old"
    old.mkdir()
    (old / "initial.json").write_text(json.dumps(saved))
    bad_source = "def recover(s): return 'drink' if s.power < 1.0 else 'done'"

    def response(**cmd):
        return dict(prompt_eval_count=50, message=dict(content=json.dumps(cmd)))

    first = dict(
        response=response(tool="edit_skill", skill="recover", source=bad_source),
        receipt=dict(draft=1, changed=1),
    )
    (old / "turn-01.json").write_text(json.dumps(first))
    (old / "turn-02.json").write_text("must never read past rejection")

    def ask(messages):
        result = json.loads(messages[-1]["content"])["result"]
        if len(messages) == 4:
            assert "s.power_fraction" in result["error"]
            assert not lab.drafts
            return response(
                tool="edit_skill",
                skill="recover",
                source="def recover(s): return 'drink' if 'drink' in s.ready else 'done'",
            )
        assert len(messages) == 6 and result["draft"] == 1
        return response(
            tool="submit_for_trial",
            draft=1,
            event=1,
            step=1,
            command="drink",
            hypothesis="A different action",
            measure="delta",
        )

    out = tmp_path / "new"
    driver["run"](lab, out, ask, replay_until_error=old)
    assert lab.selected == lab.drafts[1]
    assert json.loads((out / "turn-01.json").read_text())["response"]["replayed_turn"] == 1
    assert "replayed_turn" not in json.loads((out / "turn-02.json").read_text())["response"]
    history["history"] = []
    saved[1]["content"] = json.dumps(history)
    (old / "initial.json").write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="Different source or gameplay"):
        driver["run"](lab, tmp_path / "different", ask, replay_until_error=old)


def test_blind_field_review_has_only_field_skills_and_no_previous_advice(lab, tmp_path):
    import json
    import runpy
    from pathlib import Path

    run = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))["run"]
    skills = {name: lab.sources[name] for name in PHASES}
    for event in lab.events:
        event.update(target="encounter", seconds=1, result="done")
    field = SkillLab(skills, dict(spellbook=[], talents={"class": "mage"}), lab.sessions)
    proposal = "def recover(s): return 'drink' if 'drink' in s.ready else 'done'"
    requests = iter(
        [
            dict(tool="edit_skill", skill="recover", source=skills["recover"]),
            dict(tool="edit_skill", skill="recover", source=proposal),
            dict(
                tool="submit_for_trial",
                draft=2,
                event=1,
                step=1,
                command="drink",
                hypothesis="test",
                measure="test",
            ),
        ]
    )

    def ask(messages):
        assert "six skills" not in messages[0]["content"]
        overview = json.loads(messages[1]["content"])
        assert set(overview["implementations"]) == set(PHASES)
        assert "your_previous_proposal_before_these_trials" not in overview
        assert "previous_attempt" not in overview
        return dict(message=dict(content=json.dumps(next(requests))), prompt_eval_count=50)

    out = tmp_path / "review"
    run(field, out, ask, build="Frost")
    assert field.drafts[1].town == field.selected.town == ""
    assert proposal in (out / "Frost.candidate.txt").read_text()
    assert not (out / "Shadow.candidate.txt").exists()
    assert not (out / "town.py.txt").exists()


def test_review_guards_the_configured_context_and_replays_old_limits(lab, tmp_path):
    import runpy
    from pathlib import Path

    run = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))["run"]
    for event in lab.events:
        event.update(target="encounter", seconds=1, result="done")
    response = dict(
        message=dict(content='{"tool":"decline","reason":"done"}'), prompt_eval_count=15000
    )
    with pytest.raises(ValueError, match="context exhausted"):
        run(lab, tmp_path / "default", lambda _: response)
    response["settings"] = dict(num_ctx=24576)
    run(lab, tmp_path / "extended", lambda _: response)
    assert (tmp_path / "extended" / "turn-01.json").is_file()
    response["prompt_eval_count"] = 24000
    with pytest.raises(ValueError, match="context exhausted"):
        run(lab, tmp_path / "full", lambda _: response)


def test_old_review_resumes_with_its_original_index(lab, tmp_path):
    import json
    import runpy
    from pathlib import Path

    run = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))["run"]
    for event in lab.events:
        event.update(target="encounter", seconds=1, result="done")
    result = dict(message=dict(content='{"tool":"decline","reason":"done"}'), prompt_eval_count=50)
    old = tmp_path / "previous"
    run(lab, old, lambda _: result)
    path = old / "initial.json"
    prompt = json.loads(path.read_text())
    prompt[1]["content"] = json.dumps(lab.overview(deltas=False), separators=(",", ":"))
    path.write_text(json.dumps(prompt))
    replay = tmp_path / "restored"
    run(lab, replay, lambda _: pytest.fail("unexpected inference"), resume_from=old)
    assert json.loads((replay / "initial.json").read_text()) == prompt


def test_experiment_evidence_is_read_only_and_locally_numbered(lab):
    prior = dict(lab.events[0], target="historical", seconds=2, result="done")
    lab.past[2] = [[prior]]
    request = dict(tool="inspect_experiment", trial=2, session=1)
    assert lab.call(request)["history"][0][:4] == [1, 1, "recover", "historical"]
    assert lab.call(dict(request, event=1))[0]["actions"] == prior["actions"]
    for wrong in [dict(session=0), dict(trial=1), dict(event=2)]:
        with pytest.raises(ValueError):
            lab.call({**request, **wrong})
    assert prior not in lab.events


def test_truncation_explains_failure_and_bounds_retries(tmp_path, lab):
    import json
    import runpy
    from pathlib import Path

    run = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))["run"]
    calls = []
    for i, event in enumerate(lab.events):
        event.update(target=f"target {i}", seconds=2, result="done")

    def ask(messages):
        calls.append(messages)
        if len(calls) == 2:
            assert messages[-2]["content"] == ""
            feedback = json.loads(messages[-1]["content"])["result"]
            assert "output token limit (16384)" in feedback["error"]
        return dict(
            message=dict(content='{"tool":"decline","reason":"ignore partial"}'),
            prompt_eval_count=100,
            done_reason="length",
            eval_count=16384,
        )

    with pytest.raises(SystemExit, match="consecutive token"):
        run(lab, tmp_path / "review", ask)
    assert len(calls) == 2
    with pytest.raises(SystemExit, match="consecutive token"):
        run(
            lab,
            tmp_path / "copy",
            lambda _: pytest.fail("unexpected inference"),
            resume_from=tmp_path / "review",
        )


def test_combat_history_exposes_only_recorded_timers():
    from wowswarm.evaluation.skill_review import inspect, session

    fight = dict(
        number=1,
        pull={},
        end={},
        combat=dict(seconds=12, alive=True, dead=True, level=30, trace=[]),
    )
    old = dict(fight, evocation_at_pull=dict(remaining_ms=461302))
    timers = {"Evocation": 0, "Ice Block": 125000}
    records = session([], dict(rounds=[fight, old, dict(old, cooldowns_at_pull_ms=timers)]))
    unknown, partial, current = inspect([1, 2, 3], records)
    assert "cooldowns_at_start_ms" not in unknown
    assert partial["cooldowns_at_start_ms"] == {"Evocation": 461302}
    assert current["cooldowns_at_start_ms"] == timers


def test_named_supplies_and_counts_work_across_one_consumed_stack(lab):
    event = lab.events[0]
    for row in lab.events:
        row.update(target="x", seconds=1, result="done")
        row["start"]["inventory_counts"] = {"1645": 3, "3927": 1}
        row["end"]["inventory_counts"] = {"1645": 2, "3927": 1}
    event["actions"][0]["command"] = "drink"
    lab.sources["recover"] = (
        "def recover(s): return 'drink' if s.drink_count==3 and 'drink' in s.ready else 'done'"
    )
    for row in lab.events[1:]:
        row["start"]["inventory_counts"]["1645"] = 2
    view = lab.overview()
    assert "inspect_supplies" in view["supply_api"]
    assert view["supply_changes"][0]["items"]["Moonberry Juice"] == dict(before=3, after=2)
    receipt = lab.call(dict(tool="inspect_supplies", event=1, step=1))
    assert receipt["items"]["Moonberry Juice"] == dict(before=3, after=2)
    assert receipt["changes"] == {"hp": 0, "power": 85}
    assert receipt["items"]["Fine Aged Cheddar"] == dict(before=1, after=1)
    source = """def recover(s):
    if s.food_count>0 and s.drink_count>1 and 'drink Moonberry Juice' in s.ready:
        return 'drink Moonberry Juice'
    return 'done'"""
    result = lab.edit_skill("recover", source)
    assert result["changed"] == 2
    assert lab.submit_for_trial(1, 2, 1, "drink Moonberry Juice", "claim", "test")["accepted"]
    with pytest.raises(ValueError, match="not a recover command"):
        lab.edit_skill("recover", source.replace("Moonberry Juice", "Unknown Juice"))


def test_reviewer_gets_enemy_fraction_without_ambiguous_health_bar():
    import runpy
    from pathlib import Path

    visible = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))[
        "visible_receipt"
    ]
    action = dict(hp=1110, enemy_hp=1.0, target_hp=100)
    page = visible([dict(actions=[action])])
    assert page[0]["actions"] == [dict(hp=1110, enemy_hp=1.0)]
    assert action["target_hp"] == 100
