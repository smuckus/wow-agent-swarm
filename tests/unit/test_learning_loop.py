import asyncio
import json
import sqlite3
import subprocess
from contextlib import closing

import pytest

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.inference import ModelReply
from wowswarm.inference.admission import AdmissionQueueFull
from wowswarm.runtime import ReactionScheduler, Skill, SkillLibrary, SkillRef, SkillResult
from wowswarm.runtime.authoring import WORKSPACE_DRAFT_TOKENS
from wowswarm.runtime.episodes import LearningEpisodes
from wowswarm.runtime.learning import LearningLoop, _validate_candidate
from wowswarm.runtime.library import WORKSPACE_TRIAL_DECISIONS, WORKSPACE_TRIAL_SECONDS
from wowswarm.runtime.skill_workspace import SkillWorkspace


class Player:
    def __init__(self):
        self.journal = Journal()

    def snapshot(self, **_options):
        return {
            "character": {"alive": True, "guid": "player"},
            "journal_id": self.journal.id,
            "event_sequence": self.journal.sequence,
            "state_version": self.journal.state_version,
        }

    def events(self, *, after):
        return self.journal.query(after=after)

    def observe_events(self, kinds, *, after=None, max_pending=256):
        return ObservationStream(self.journal, kinds, after, max_pending)


@pytest.mark.parametrize(
    "errors",
    [
        ("schema", "entry"),
        ("watch", "child"),
        ("binding", "unused"),
    ],
)
def test_episode_reflects_validates_publishes_and_checks_observed_trial_progress(tmp_path, errors):
    async def scenario():
        player = Player()
        actions = []

        async def craft(context):
            actions.append(context.inputs["recipe"])
            return SkillResult("done", "Crafted")

        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {"craft": lambda _: Skill("craft", craft)},
        )
        library.save(
            SkillRef("craft", "1"),
            "craft",
            input_schema={
                "recipe": {"type": "string", "required": True},
            },
        )
        recorder = LearningEpisodes(player, tmp_path / "episodes", "Make a potion")

        class Reflector:
            async def complete(self, messages, **_options):
                evidence = json.loads(messages[1]["content"])["episode"]
                assert evidence["kind"] == "action_cycle"
                assert [step["action"] for step in evidence["cycle"]] == ["buy", "craft"] * 2
                return ModelReply(
                    json.dumps(
                        {
                            "observation": "The repeated craft attempts produced no potion.",
                            "strategy": "Verify ingredients and perform one craft attempt.",
                            "event_sequences": [],
                            "author_skill": True,
                        }
                    )
                )

        feedback = {
            "schema": "edits[1].input_schema['recipe'].required must be a boolean",
            "entry": "entry_skill 'craft' is not in the authored workspace",
            "watch": "edits[1].body[0].watch must be next to call in the same object",
            "child": "unknown skill: missing_skill",
            "binding": "edits[1].body[0].call.inputs.recipe passes literal 'inputs.recipe'",
            "unused": "edits[1].body does not read required input 'recipe'",
        }

        class Author:
            async def complete(self, messages, *, max_tokens):
                assert max_tokens == WORKSPACE_DRAFT_TOKENS
                evidence = json.loads(messages[1]["content"])["evidence"]
                assert evidence["reflection"]["author_skill"] is True
                edit = {
                    "name": "craft_once",
                    "description": "Attempt one craft.",
                    "guidance": {
                        "episode_observation": "Repeated craft attempts produced no potion.",
                        "when_to_use": "Reagents are ready.",
                        "how_to_use": "Pass the recipe to attempt one craft.",
                    },
                    "input_schema": {"recipe": {"type": "string", "required": True}},
                    "body": [
                        {
                            "call": {
                                "skill": "craft",
                                "inputs": {"recipe": {"get": ["inputs", "recipe"]}},
                            }
                        }
                    ],
                }
                child = {**edit, "name": "craft_child"}
                parent = {
                    **edit,
                    "body": [
                        {
                            "call": {
                                "skill": "craft_child",
                                "inputs": {"recipe": {"get": ["inputs", "recipe"]}},
                            }
                        }
                    ],
                }
                entry = "craft_once"
                assert json.loads(messages[1]["content"])["existing_authored_entries"] == []
                attempt = (len(messages) - 2) // 2
                if attempt:
                    assert feedback[errors[attempt - 1]] in messages[-1]["content"]
                error = (*errors, None)[attempt]
                if error == "schema":
                    child["input_schema"] = {"recipe": {"type": "string", "required": "true"}}
                elif error == "entry":
                    entry = "craft"
                elif error == "watch":
                    child["body"] = [{"watch": {"when": True, "then": edit["body"]}}]
                elif error == "child":
                    child["body"] = [
                        {
                            "call": {
                                "skill": "missing_skill",
                                "inputs": {"recipe": {"get": ["inputs", "recipe"]}},
                            },
                        }
                    ]
                elif error in {"binding", "unused"}:
                    value = "inputs.recipe" if error == "binding" else "recipe"
                    child["body"] = [{"call": {"skill": "craft", "inputs": {"recipe": value}}}]
                return ModelReply(
                    json.dumps(
                        {
                            "entry_skill": entry,
                            "edits": [parent, child],
                        }
                    )
                )

        loop = LearningLoop(recorder.directory, library, Reflector(), Author())
        async with loop.run(), recorder.watch():
            for action in ("buy", "craft") * 2:
                recorder.record_attempt(
                    {
                        "action": action,
                        "args": {"recipe": "Potion"} if action == "craft" else {},
                        "position": [0, 0],
                    },
                    player.snapshot(),
                )
        [record_path] = loop.outputs.glob("*.json")
        record = json.loads(record_path.read_text())
        assert record["status"] == "published"
        assert len(record["rejected_drafts"]) == len(errors)
        for index, error in enumerate(errors):
            draft = record["rejected_drafts"][index]
            assert draft["attempt"] == index + 1
            assert feedback[error] in draft["error"]
            assert not draft["truncated"]
            assert len(json.loads(draft["content"])["edits"]) == 2
        ref = library.latest("craft_once").ref
        assert record["sandbox"]["calls"] == [
            {"skill": "craft_child", "revision": ref.revision, "inputs": {"recipe": "Potion"}},
            {"skill": "craft", "revision": "1", "inputs": {"recipe": "Potion"}},
        ]
        assert not actions
        assert library.trial_status(ref) == "pending"

        async with loop.run():
            pass
        assert [card.ref for card in library.authored_cards()] == [ref]
        scheduler = ReactionScheduler(player, {}, library=library)
        assert await scheduler.run(ref, recipe="Potion") == SkillResult("done", "Crafted")
        assert actions == ["Potion"]
        assert library.assess_trial(ref, "first", died=False, proof=None) == "pending"
        proof = {"kind": "crafted", "outputs": [{"item": 118, "count": 1}]}
        assert library.assess_trial(ref, "second", died=False, proof=proof) == "accepted"
        assert library.card(ref).trial_status == "accepted"
        assert library.latest("craft_child").ref.revision == ref.revision

    asyncio.run(scenario())


def test_rejected_trial_stays_in_catalog_and_falls_back_to_previous_revision(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {})
    definition = {
        "name": "scout_safely",
        "description": "Prototype",
        "input_schema": {},
        "body": [{"return": {"status": "needs_replan", "reason": "Stop."}}],
    }
    prior = library.publish_authored(definition)
    ref = library.publish_authored(
        {**definition, "description": "Trial"},
        trial_episode="episode.json",
    )
    assert library.assess_trial(ref, "a", died=False, proof=None) == "pending"
    assert library.assess_trial(ref, "a", died=False, proof=None) == "pending"
    assert library.assess_trial(ref, "b", died=False, proof=None) == "pending"
    assert library.assess_trial(ref, "c", died=False, proof=None) == "rejected"
    assert library.latest(ref.name).ref == prior
    assert [card.ref for card in library.authored_cards()] == [prior]
    assert library.catalog()[0].trial_status == "rejected"


@pytest.mark.parametrize("reason", ["time_limit", "decision_limit"])
def test_workspace_waits_for_dispatch_and_does_not_block_other_candidates(tmp_path, reason):
    path = tmp_path / "skills.sqlite"
    library = SkillLibrary(path, {})
    definition = {
        "name": "scout_safely",
        "description": "Prototype",
        "input_schema": {},
        "body": [{"return": {"status": "needs_replan", "reason": "Stop."}}],
    }
    ref = SkillRef("scout_safely", "authored-" + "a" * 40)
    library.publish_workspace({ref: definition}, ref, episode="older.json")
    other = SkillRef("look_around", "authored-" + "b" * 40)
    library.publish_workspace(
        {other: {**definition, "name": other.name}},
        other,
        episode="other.json",
    )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE skill_trial SET published_at=published_at-?", (WORKSPACE_TRIAL_SECONDS + 1,)
        )
    for _ in range(WORKSPACE_TRIAL_DECISIONS + 1):
        assert not library.advance_workspace_trial_windows(decision_completed=True)
    assert library.trial_status(ref) == library.trial_status(other) == "pending"
    assert library.start_workspace_trial(ref)["status"] == "started"
    assert library.start_workspace_trial(ref) is None

    if reason == "decision_limit":
        for _ in range(WORKSPACE_TRIAL_DECISIONS - 1):
            assert not library.advance_workspace_trial_windows(decision_completed=True)
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "UPDATE skill_trial SET started_at=started_at-?", (WORKSPACE_TRIAL_SECONDS + 1,)
            )

    library = SkillLibrary(path, {})
    [expired] = library.advance_workspace_trial_windows(
        decision_completed=reason == "decision_limit",
    )
    assert expired["status"] == "expired_untested" and expired["reason"] == reason
    assert expired["attempts"] == 0 and library.selection_blocked(ref)
    assert library.trial_status(other) == "pending"
    assert library.authored_definition(ref) == definition

    newer = SkillRef(other.name, "authored-" + "c" * 40)
    library.publish_workspace(
        {newer: {**definition, "name": newer.name}},
        newer,
        episode="newer.json",
    )
    assert library.trial_status(other) == "superseded_untested"
    assert library.latest(other.name).ref == newer


def test_combat_dry_run_rejects_a_cast_from_the_recorded_unready_state(tmp_path):
    async def scenario():
        async def cast(_context):
            raise AssertionError("The sandbox issued a live cast")

        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {"cast": lambda _: Skill("cast", cast)},
        )
        library.save(
            SkillRef("cast", "1"),
            "cast",
            input_schema={
                "spell": {"type": "string", "required": True},
            },
        )
        program = {
            "name": "combat_rotation",
            "description": "Attempt a cast.",
            "input_schema": {},
            "body": [{"call": {"skill": "cast", "revision": "1", "inputs": {"spell": "42"}}}],
        }
        ref = SkillRef(program["name"], "authored-" + "a" * 40)
        spell = {"id": 42, "name": "Test Strike", "ready": False}
        episode = {"kind": "combat_trial", "observations_before_action": {"spellbook": [spell]}}
        with pytest.raises(ValueError, match="opening snapshot has '42' unready"):
            await _validate_candidate(
                library,
                {ref: program},
                ref,
                episode,
                edited_skills={ref.name},
            )
        spell["ready"] = True
        outcome = await _validate_candidate(
            library,
            {ref: program},
            ref,
            episode,
            edited_skills={ref.name},
        )
        assert outcome["result"] == "done"

    asyncio.run(scenario())


def test_reject_pending_workspace_retains_exact_source_and_allows_revision(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {})
    definition = {
        "name": "scout_safely",
        "description": "Prototype",
        "input_schema": {},
        "body": [{"return": {"status": "needs_replan", "reason": "Stop."}}],
    }
    rejected = SkillRef("scout_safely", "authored-" + "a" * 40)
    revision = SkillRef("scout_safely", "authored-" + "b" * 40)
    library.publish_workspace({rejected: definition}, rejected, episode="original.json")
    assert not library.reject_trial(revision)
    assert library.reject_trial(rejected)
    assert library.authored_definition(rejected) == definition
    assert library.trial_status(rejected) == "rejected"
    library.publish_workspace({revision: definition}, revision, episode="revised.json")
    assert not library.reject_trial(rejected)
    assert library.trial_status(revision) == "pending"


def test_workspace_child_edit_changes_call_at_new_commit_without_editing_parent(tmp_path):
    async def scenario():
        player = Player()
        library = SkillLibrary(tmp_path / "skills.sqlite", {})
        child = {
            "name": "child_skill",
            "description": "Original child",
            "input_schema": {},
            "body": [{"return": {"status": "done", "reason": "original"}}],
        }
        original_child = library.publish_authored(child)
        original_parent = library.publish_authored(
            {
                "name": "parent_skill",
                "description": "Calls the child",
                "input_schema": {},
                "body": [{"call": {"skill": "child_skill", "inputs": {}}}],
            }
        )
        workspace = SkillWorkspace(tmp_path / "skills.git", library)
        first = workspace.prepare([child], "parent_skill", "first")
        library.publish_workspace(first.programs, first.entry, episode="first")
        library.assess_trial(first.entry, "first-use", died=False, proof={"observed": True})

        edit = {**child, "body": [{"return": {"status": "done", "reason": "changed"}}]}
        candidate = workspace.prepare([edit], "parent_skill", "second")
        new_parent = candidate.entry
        new_child = SkillRef("child_skill", new_parent.revision)
        library.publish_workspace(candidate.programs, new_parent, episode="second")

        def git_show(pointer):
            return subprocess.check_output(
                ["git", f"--git-dir={workspace.path}", "show", pointer],
                text=True,
            )

        assert git_show(f"{first.commit}:parent_skill.json") == git_show(
            f"{candidate.commit}:parent_skill.json"
        )
        assert library.selection_blocked(new_child)
        assert library.latest("child_skill").ref.revision == first.entry.revision
        scheduler = ReactionScheduler(player, {}, library=library)
        assert await scheduler.run(original_parent) == SkillResult("done", "original")
        assert await scheduler.run(new_parent) == SkillResult("done", "changed")
        assert library.assess_trial(new_parent, "second-use", died=True, proof=None) == "rejected"
        assert library.latest("parent_skill").ref == first.entry
        assert library.latest("child_skill").ref.revision == first.entry.revision

        revised = workspace.prepare([edit], "parent_skill", "third")
        library.publish_workspace(revised.programs, revised.entry, episode="third")
        assert await scheduler.run(revised.entry) == SkillResult("done", "changed")
        assert (
            library.assess_trial(
                revised.entry,
                "third-use",
                died=False,
                proof={"observed": True},
            )
            == "accepted"
        )
        assert library.latest("child_skill").ref.revision == f"authored-{revised.commit}"
        assert library.accepted_workspace() == revised.commit
        assert library.authored_definition(original_parent)["body"][0]["call"]["revision"] == (
            original_child.revision
        )

    asyncio.run(scenario())


def test_authored_child_with_invalid_runtime_args_replans_without_crashing(tmp_path):
    async def scenario():
        player = Player()

        async def healthy(_context):
            return SkillResult("done", "still running")

        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {"healthy": lambda _: Skill("healthy", healthy)},
        )
        child = SkillRef("healthy", "1")
        library.save(
            child,
            "healthy",
            input_schema={
                "number": {"type": "integer", "required": True},
            },
        )
        parent = library.publish_authored(
            {
                "name": "bad_runtime_args",
                "description": "An invalid child input",
                "input_schema": {},
                "body": [{"call": {"skill": "healthy", "inputs": {"number": "invalid"}}}],
            }
        )
        scheduler = ReactionScheduler(player, {}, library=library)
        result = await scheduler.run(parent)
        assert result.status == "needs_replan"
        assert await scheduler.run(child, number=1) == SkillResult("done", "still running")

    asyncio.run(scenario())


def test_workspace_rejects_recursive_drafts_and_allows_repeated_road_calls(tmp_path):
    async def scenario():
        calls = []

        async def follow(context):
            calls.append(context.inputs["heading"])
            return SkillResult("done", "Road leg completed")

        player = Player()
        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {"follow_road": lambda _: Skill("follow_road", follow)},
        )
        library.save(
            SkillRef("follow_road", "1"),
            "follow_road",
            input_schema={"heading": {"type": "string", "required": True}},
        )

        def draft(name, child):
            return {
                "name": name,
                "description": "Follow a road",
                "input_schema": {},
                "body": [{"call": {"skill": child, "inputs": {"heading": "N"}}}],
            }

        workspace = SkillWorkspace(tmp_path / "skills.git", library)
        with pytest.raises(ValueError, match="Recursive skill dependency"):
            workspace.prepare([draft("a", "b"), draft("b", "a")], "a", "cycle")
        assert not workspace.path.exists()
        wrapper = draft("two_road_legs", "follow_road")
        wrapper["body"] *= 2
        trial = workspace.prepare([wrapper], "two_road_legs", "road")
        library.publish_workspace(trial.programs, trial.entry, episode="road")
        scheduler = ReactionScheduler(player, {}, library=library)
        assert (await scheduler.run(trial.entry)).status == "done"
        assert calls == ["N", "N"]

    asyncio.run(scenario())


def test_runtime_failure_cancels_learning_without_draining_episodes(tmp_path, monkeypatch):
    async def scenario():
        started = asyncio.Event()
        cancelled = asyncio.Event()
        directory = tmp_path / "episodes"
        directory.mkdir()
        episode = directory / "pending.json"
        episode.write_text("{}")
        learning = LearningLoop(directory, SkillLibrary(tmp_path / "skills.sqlite", {}), None, None)

        async def pending_authoring(_stop):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        monkeypatch.setattr(learning, "_work", pending_authoring)
        with pytest.raises(RuntimeError, match="planner failure"):
            async with learning.run():
                await started.wait()
                raise RuntimeError("planner failure")
        assert cancelled.is_set()
        assert episode.exists()

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


@pytest.mark.parametrize("recurring_only", [False, True])
def test_rejected_noncombat_trial_revises_exact_entry_with_its_recorded_inputs(
    tmp_path, recurring_only
):
    async def scenario():
        player = Player()

        async def equip(_context):
            raise AssertionError("A revision must replay in the sandbox")

        inputs = {"item": {"type": "string", "required": True}}
        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {"equip": lambda _: Skill("equip", equip)},
        )
        library.save(SkillRef("equip", "1"), "equip", input_schema=inputs)
        program = {
            "name": "equip_upgrade",
            "description": "Equip a carried item.",
            "input_schema": inputs,
            "guidance": {
                "episode_observation": "The first equip attempt failed.",
                "when_to_use": "When carrying an upgrade.",
                "how_to_use": "Pass the observed item name.",
            },
            "body": [{"call": {"skill": "equip", "inputs": {"item": {"get": ["inputs", "item"]}}}}],
        }
        workspace = SkillWorkspace(tmp_path / "skills.git", library)
        old = workspace.prepare([program], program["name"], "old.json")
        library.publish_workspace(old.programs, old.entry, episode="old.json")
        assert library.reject_trial(old.entry)
        recorder = LearningEpisodes(player, tmp_path / "episodes", "Equip an upgrade")
        recorder.record_trial_failure(
            player.snapshot(),
            {
                "skill": old.entry.name,
                "revision": old.entry.revision,
                "status": "rejected",
                "args": {"item": "Field Boots"},
                "result": "equipping in the wrong slot failed",
            },
        )

        class Reflector:
            async def complete(self, messages, **_options):
                evidence = json.loads(messages[1]["content"])["episode"]
                assert evidence["previous_authored_revision"]["revision"] == old.entry.revision
                assert evidence["trial"]["args"] == {"item": "Field Boots"}
                return ModelReply(
                    json.dumps(
                        {
                            "observation": evidence["trial"]["result"],
                            "strategy": "Allow equip to resolve the slot from the carried item.",
                            "event_sequences": [],
                            "author_skill": True,
                        }
                    )
                )

        class Author:
            async def complete(self, messages, **_options):
                request = json.loads(messages[1]["content"])
                assert request["available_children"][0]["name"] == "equip"
                assert "Revise equip_upgrade" in request["evidence"]["revision_task"]
                if len(messages) == 2:
                    wrong_name = {**program, "name": "another_equip_skill"}
                    return ModelReply(
                        json.dumps(
                            {
                                "entry_skill": wrong_name["name"],
                                "edits": [wrong_name],
                            }
                        )
                    )
                if len(messages) == 4:
                    assert "Revise equip_upgrade as the entry_skill" in messages[-1]["content"]
                    wrong_inputs = {
                        **program,
                        "body": [
                            {
                                "call": {
                                    "skill": "equip",
                                    "inputs": {"target": {"get": ["inputs", "item"]}},
                                }
                            }
                        ],
                    }
                    return ModelReply(
                        json.dumps(
                            {
                                "entry_skill": program["name"],
                                "edits": [wrong_inputs],
                            }
                        )
                    )
                assert "unexpected target; missing item" in messages[-1]["content"]
                updated = {**program, "description": "Use the item's natural equipment slot."}
                return ModelReply(json.dumps({"entry_skill": program["name"], "edits": [updated]}))

        loop = LearningLoop(
            recorder.directory, library, Reflector(), Author(), recurring_only=recurring_only
        )
        async with loop.run():
            pass
        [path] = loop.outputs.glob("*.json")
        result = json.loads(path.read_text())
        assert result["status"] == "published"
        assert result["skill"] == old.entry.name and result["revision"] != old.entry.revision
        assert result["sandbox"]["calls"][0]["inputs"] == {"item": "Field Boots"}
        assert library.trial_status(old.entry) == "rejected"

    asyncio.run(scenario())


def test_same_name_trial_pins_starter_and_falls_back_after_failure(tmp_path):
    async def scenario():
        calls = []

        async def search(context):
            calls.append(context.inputs)
            return SkillResult("needs_replan", "target remained out of sight")

        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {"search": lambda _: Skill("search", search)},
        )
        starter = SkillRef("search", "43")
        contract = {
            "target": {"type": "string", "required": True, "minLength": 1},
            "heading": {"type": ["string", "null"]},
        }
        library.save(starter, "search", input_schema=contract, defaults={"heading": "N"})
        draft = {
            "name": "search",
            "description": "Search using an eastern bearing.",
            "input_schema": {},
            "body": [
                {
                    "call": {
                        "skill": "search",
                        "inputs": {
                            "target": {"get": ["inputs", "target"]},
                            "heading": "E",
                        },
                    }
                }
            ],
        }
        workspace = SkillWorkspace(tmp_path / "skills.git", library)
        trial = workspace.prepare([draft], "search", "search-failed.json")
        library.publish_workspace(trial.programs, trial.entry, episode="search-failed.json")
        library.save(
            SkillRef("search", "44"),
            "search",
            input_schema=contract,
            defaults={"heading": "N"},
        )
        active = library.latest("search")
        assert active.ref == trial.entry and active.inputs == contract
        assert library.authored_definition(active.ref)["body"][0]["call"]["revision"] == "43"
        scheduler = ReactionScheduler(Player(), {}, library=library)
        result = await scheduler.run(active.ref, target="Traveler")
        assert result.status == "needs_replan" and calls[-1]["heading"] == "E"
        assert (
            library.assess_trial(
                active.ref,
                "trial",
                died=False,
                proof=None,
                failed=True,
            )
            == "rejected"
        )
        assert library.latest("search").ref == SkillRef("search", "44")
        await scheduler.run(library.latest("search").ref, target="Traveler")
        assert calls[-1]["heading"] == "N"
        assert library.catalog()[0].ref == active.ref
        next_trial = workspace.prepare([draft], "search", "learned.json")
        library.publish_workspace(next_trial.programs, next_trial.entry, episode="learned.json")
        assert (
            library.assess_trial(
                next_trial.entry,
                "success",
                died=False,
                proof={"kind": "search_target_reached"},
            )
            == "accepted"
        )
        replacement = workspace.prepare([draft], "search", "replacement.json")
        library.publish_workspace(
            replacement.programs,
            replacement.entry,
            episode="replacement.json",
        )
        assert library.reject_trial(replacement.entry)
        assert library.latest("search").ref == next_trial.entry

    asyncio.run(scenario())


def test_temporary_admission_limit_keeps_a_learning_episode_retryable(tmp_path):
    async def scenario():
        library = SkillLibrary(tmp_path / "skills.sqlite", {})
        player = Player()
        recorder = LearningEpisodes(player, tmp_path / "episodes", "Learn from one failed trial")
        recorder.record_success(player.snapshot(), {"kind": "quest_rewarded"})
        [episode] = recorder.directory.glob("*.json")

        class Reflector:
            attempts = 0

            async def complete(self, _messages, **_options):
                self.attempts += 1
                if self.attempts == 1:
                    raise AdmissionQueueFull("full")
                return ModelReply(
                    json.dumps(
                        {
                            "observation": "The quest was rewarded.",
                            "strategy": "Remember the successful interaction.",
                            "event_sequences": [],
                            "author_skill": False,
                        }
                    )
                )

        loop = LearningLoop(recorder.directory, library, Reflector(), None, prioritize_recent=True)
        loop.outputs.mkdir()
        await loop._process(episode)
        result_path = loop.outputs / episode.name
        result = json.loads(result_path.read_text())
        assert result["status"] == "waiting_for_admission"
        assert not loop._pending()
        result["retry_at"] = 0
        result_path.write_text(json.dumps(result))
        [(retry, previous)] = loop._pending()
        assert retry == episode
        await loop._process(retry, previous)
        assert json.loads(result_path.read_text())["status"] == "reflected"

    asyncio.run(scenario())


def test_repeated_deaths_share_work_but_new_progress_and_trial_rejections_do_not(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {})
    episodes = tmp_path / "episodes"
    episodes.mkdir()

    def death(number, *, enemy="Wendigo", progress=None):
        path = episodes / f"{number:02}-death.json"
        path.write_text(
            json.dumps(
                {
                    "kind": "death",
                    "goal": "Explore",
                    "last_verified_progress": progress,
                    "observations": {
                        "character": {"guid": "player", "map_id": 0, "location": {"area_id": 12}},
                        "nearby": [{"guid": f"enemy-{number}", "name": enemy, "level": 4}],
                    },
                    "events": [
                        {"kind": "melee", "attacker": f"enemy-{number}", "target": "player"}
                    ],
                }
            )
        )
        return path

    old, latest = death(1), death(2)
    distinct = death(3, enemy="Wolf")
    after_progress = death(4, progress={"kind": "quest_rewarded", "quest": 9})
    trial = episodes / "05-trial_failed.json"
    trial.write_text('{"kind":"trial_failed"}')
    loop = LearningLoop(episodes, library, None, None, prioritize_recent=True)
    loop.outputs.mkdir()

    groups = dict(
        loop._coalesce(
            [(path, None) for path in (old, latest, distinct, after_progress, trial)],
            {},
        )
    )
    assert set(groups) == {latest, distinct, after_progress, trial}
    assert groups[latest]["coalesced_episodes"] == [old.name]
    assert groups[trial] is None
    assert loop._coalesce([(old, None)], {groups[latest]["failure_loop"]: latest.name}) == []
    assert json.loads((loop.outputs / old.name).read_text())["representative"] == latest.name


def test_selective_learning_waits_for_comparable_distinct_encounters(tmp_path):
    async def scenario():
        player = Player()
        recorder = LearningEpisodes(player, tmp_path / "episodes", "Explore", recurring_only=True)
        context = {
            "phase": "approach",
            "threat_count": 3,
            "level_delta": 1,
            "health_fraction": 0.9,
            "resource_fraction": 0.8,
            "exit_kind": "known",
        }
        encounter = {
            "id": "first",
            "choices": [{"tactic": "direct", "context": context}],
            "attacker_count": 3,
            "additional_attacker_count": 2,
            "deaths": 1,
        }
        recorder.encounter_summary = lambda snapshot: encounter if snapshot["character"] else None
        snapshot = player.snapshot()
        snapshot["quest_log"] = {}
        snapshot["quests"] = {7: {"title": "Unaccepted Quest"}}
        seen = []

        class Reflector:
            async def complete(self, messages, **_options):
                payload = json.loads(messages[1]["content"])
                seen.append(payload["episode"])
                assert "timing alone does not establish the cause" in messages[0]["content"]
                return ModelReply(
                    json.dumps(
                        {
                            "observation": "The direct approaches pulled more attackers.",
                            "strategy": "Inspect the alternative route and exit.",
                            "event_sequences": [],
                            "author_skill": False,
                        }
                    )
                )

        library = SkillLibrary(tmp_path / "skills.sqlite", {"retreat": lambda _: None})
        library.save(SkillRef("retreat", "1"), "retreat")
        loop = LearningLoop(recorder.directory, library, Reflector(), None, recurring_only=True)
        loop.outputs.mkdir()

        def emit_death(action, encounter_id):
            encounter["id"] = encounter_id
            recorder.record_attempt({"action": action, "revision": "1"}, snapshot)
            dead = {**snapshot, "character": {**snapshot["character"], "alive": False}}
            recorder._observe_life(dead)

        def pending_status():
            [(path, prior)] = loop._pending()
            return path, prior

        recorder._emit("combat_trial", snapshot)
        path, prior = pending_status()
        await loop._process(path, prior)
        assert json.loads((loop.outputs / path.name).read_text())["status"] == "recorded"

        emit_death("retreat", "first")
        first, prior = pending_status()
        await loop._process(first, prior)
        assert (
            json.loads((loop.outputs / first.name).read_text())["status"] == "awaiting_recurrence"
        )
        assert not seen

        emit_death("retreat", "first")
        duplicate, prior = pending_status()
        await loop._process(duplicate, prior)
        assert (
            json.loads((loop.outputs / duplicate.name).read_text())["status"]
            == "awaiting_recurrence"
        )
        assert not seen

        emit_death("loot", "second")
        latest, prior = pending_status()
        await loop._process(latest, prior)
        [evidence] = seen
        assert evidence["same_failure_occurrences"] == 2
        assert evidence["encounter"]["id"] == "second"
        [comparison] = evidence["comparable_episodes"]
        assert comparison["encounter"]["id"] == "first"
        assert evidence["observations"]["active_quest_log"] == []
        assert "starter_revision" not in evidence and "previous_authored_revision" not in evidence

        emit_death("loot", "third")
        assert not loop._pending()
        assert len(seen) == 1

    asyncio.run(scenario())


def test_selective_episode_capture_records_two_starter_failures_before_verified_progress(tmp_path):
    player = Player()
    recorder = LearningEpisodes(player, tmp_path / "episodes", "Explore", recurring_only=True)
    for target in ("first", "second", "third"):
        recorder.record_starter_failure(
            player.snapshot(),
            {
                "action": "fight",
                "revision": "1",
                "step_id": target,
                "args": {"target": target},
                "status": "needs_replan",
            },
        )
    assert len(list(recorder.directory.glob("*.json"))) == 2
    recorder.verified_progress({"kind": "quest_kill"})
    recorder.record_starter_failure(player.snapshot(), {"action": "fight", "revision": "1"})
    assert len(list(recorder.directory.glob("*.json"))) == 3
