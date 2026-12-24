import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.inference import ModelReply
from wowswarm.runtime import (
    Reaction,
    ReactionScheduler,
    Skill,
    SkillLibrary,
    SkillMetrics,
    SkillRef,
    SkillResult,
)
from wowswarm.runtime.authoring import author_skill


class ObservedPlayer:
    def __init__(self):
        self.journal = Journal()
        self.eligible = True

    def snapshot(self, **_options):
        return {
            "state_version": self.journal.state_version,
            "event_sequence": self.journal.sequence,
            "eligible": self.eligible,
        }

    def observe_events(self, kinds, *, after=None, max_pending):
        return ObservationStream(self.journal, kinds, after, max_pending)


def test_two_scripts_reuse_saved_revisions_and_handle_child_interruption(tmp_path):
    async def scenario():
        player = ObservedPlayer()
        effects = []
        started = asyncio.Event()
        original = SkillRef("rotation", "1")
        revised = SkillRef("rotation", "2")

        async def swing(move, target):
            effects.append((move, target))

        async def wait_for_target():
            started.set()
            try:
                await asyncio.Future()
            finally:
                effects.append("child movement stopped")

        async def questing(context):
            ref = context.inputs["rotation"]
            assert context.can_call(ref, target=context.inputs["target"])
            result = await context.call(ref, target=context.inputs["target"])
            if result.reason == "precondition_invalidated":
                await context.action("report", "return to quest area")
                return SkillResult("done")
            await context.action("report", "check quest progress")
            return result

        async def gathering(context):
            result = await context.call(context.inputs["rotation"], target=context.inputs["target"])
            if result.reason == "precondition_invalidated":
                await context.action("report", "look for another node")
                return SkillResult("done")
            await context.action("report", "gather")
            return result

        async def report(message):
            effects.append(message)

        async def strike(context):
            await context.action("swing", "strike", context.inputs["target"])
            return SkillResult("done")

        async def guard(context):
            await context.action("swing", context.inputs["move"], context.inputs["target"])
            await context.action("wait_for_target")
            return SkillResult("done")

        def bind_guard(inputs):
            target = inputs["target"]
            return Skill(
                "rotation",
                guard,
                precondition=lambda snapshot, _event: bool(target) and snapshot["eligible"],
                recheck_on=("target_changed",),
            )

        path = tmp_path / "skills.sqlite"
        implementations = {
            "strike-v1": lambda _: Skill("rotation", strike),
            "guard-v1": bind_guard,
        }
        library = SkillLibrary(path, implementations)
        library.save(original, "strike-v1")
        library.save(revised, "guard-v1", defaults={"move": "guard"})
        # Reopen the saved catalog before either script uses it.
        scheduler = ReactionScheduler(
            player,
            {"swing": swing, "wait_for_target": wait_for_target, "report": report},
            library=SkillLibrary(path, implementations),
        )
        parents = (
            (
                Skill("questing", questing),
                "quest target",
                "check quest progress",
                "return to quest area",
            ),
            (Skill("gathering", gathering), "node guard", "gather", "look for another node"),
        )
        for parent, target, after_success, _ in parents:
            assert await scheduler.run(parent, rotation=original, target=target) == SkillResult(
                "done"
            )
            assert effects[-2:] == [("strike", target), after_success]
        for parent, target, _, fallback in parents:
            started.clear()
            player.eligible = True
            async with asyncio.TaskGroup() as tasks:
                work = tasks.create_task(scheduler.run(parent, rotation=revised, target=target))
                await started.wait()
                player.eligible = False
                event = player.journal.record("target_changed")
            assert work.result() == SkillResult("done")
            assert effects[-3:] == [("guard", target), "child movement stopped", fallback]
            assert any(
                record["kind"] == "skill_interrupted"
                and record["skill"] == revised.name
                and record["revision"] == revised.revision
                and record["trigger_sequence"] == event["sequence"]
                and record["reason"] == "precondition_invalidated"
                for record in scheduler.trace
            )

        outcomes = [
            record
            for record in scheduler.trace
            if record["skill"] == "rotation"
            and record["kind"] in {"skill_completed", "skill_interrupted"}
        ]
        parent_names = {
            record["invocation"]: record["skill"]
            for record in scheduler.trace
            if record["kind"] == "skill_started" and record["parent_invocation"] is None
        }
        assert [
            (parent_names[record["parent_invocation"]], record["revision"], record["kind"])
            for record in outcomes
        ] == [
            ("questing", "1", "skill_completed"),
            ("gathering", "1", "skill_completed"),
            ("questing", "2", "skill_interrupted"),
            ("gathering", "2", "skill_interrupted"),
        ]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_parent_preemption_drains_a_running_child_before_the_reaction(tmp_path):
    async def scenario():
        player = ObservedPlayer()
        effects = []
        started = asyncio.Event()
        original = SkillRef("movement", "1")

        async def move():
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                effects.append("child stopped")

        async def child(context):
            await context.action("move")
            return SkillResult("done")

        async def parent(context):
            return await context.call(context.inputs["movement"])

        async def react(_context):
            effects.append("reaction started")
            return SkillResult("done")

        library = SkillLibrary(
            tmp_path / "skills.sqlite", {"move-v1": lambda _: Skill("move", child)}
        )
        library.save(original, "move-v1")
        scheduler = ReactionScheduler(
            player,
            {"move": move},
            (Reaction("danger", ("attacked",), lambda *_: True, Skill("react", react)),),
            library=library,
        )
        async with asyncio.TaskGroup() as tasks:
            work = tasks.create_task(
                scheduler.run(Skill("parent", parent, interruptible=True), movement=original)
            )
            await started.wait()
            player.journal.record("attacked")
        assert work.result() == SkillResult("needs_replan", "cannot_resume")
        assert effects == ["child stopped", "reaction started"]
        assert any(
            record["kind"] == "skill_interrupted"
            and record["skill"] == "movement"
            and record["reason"] == "parent_stopped"
            for record in scheduler.trace
        )

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_saved_revision_cannot_be_redefined(tmp_path):
    async def local(context):
        return SkillResult("done", context.inputs["reason"])

    library = SkillLibrary(
        tmp_path / "skills.sqlite", {"local-v1": lambda _: Skill("local", local)}
    )
    ref = SkillRef("saved", "1")
    library.save(ref, "local-v1", defaults={"reason": "original"})
    library.save(ref, "local-v1", defaults={"reason": "original"})
    with pytest.raises(ValueError, match="already saved"):
        library.save(ref, "local-v1", defaults={"reason": "changed"})
    with pytest.raises(KeyError, match="unknown skill revision"):
        library.resolve(SkillRef("saved", "2"), {})
    skill, defaults = library.resolve(ref, {})
    assert (skill.name, skill.revision) == (ref.name, ref.revision)
    assert defaults == {"reason": "original"}


def test_legacy_catalog_keeps_its_bindings_and_starts_with_empty_metrics(tmp_path):
    async def local(_context):
        return SkillResult("done")

    path = tmp_path / "skills.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE skill_revision (
                name TEXT NOT NULL,
                revision TEXT NOT NULL,
                implementation TEXT NOT NULL,
                defaults TEXT NOT NULL,
                PRIMARY KEY (name, revision)
            )
        """)
        db.execute("INSERT INTO skill_revision VALUES ('saved', '1', 'local-v1', '{}')")

    ref = SkillRef("saved", "1")
    library = SkillLibrary(path, {"local-v1": lambda _: Skill("local", local)})
    assert library.describe(ref).expected_effects == ()
    assert library.resolve(ref, {})[0].run is local
    assert library.metrics(ref) == SkillMetrics()
    library.save(ref, "local-v1")
    with pytest.raises(ValueError, match="already saved"):
        library.save(ref, "local-v1", expected_effects=("Change the old revision",))
    newer = SkillRef("saved", "2")
    library.save(newer, "local-v1", expected_effects=("Reach the goal",))
    assert library.resolve(newer, {})[0].expected_effects == ("Reach the goal",)


def test_skill_catalog_lists_latest_cards_and_searches_metadata(tmp_path):
    path = tmp_path / "skills.sqlite"
    library = SkillLibrary(path, {"v1": lambda _: None, "v2": lambda _: None})
    old = SkillRef("kick", "1")
    latest = SkillRef("kick", "2")
    talk = SkillRef("talk", "1")
    library.save(
        old,
        "v1",
        description="Old kick",
        expected_effects=("enemy staggered",),
        tags=("combat",),
    )
    library.save(
        latest,
        "v2",
        description="Kick a remembered melee target.",
        input_schema={
            "target": {
                "type": "string",
                "required": True,
                "description": "Visible target name.",
            }
        },
        expected_effects=("enemy interrupted",),
        tags=("combat", "interrupt"),
    )
    library.save(
        talk,
        "v1",
        description="Open dialogue with a nearby NPC.",
        input_schema={"target": {"type": "string", "required": True, "description": "NPC name."}},
        tags=("social", "dialogue"),
    )
    library.record_outcome(
        latest,
        "attempt-1",
        "success",
        reason=None,
        duration_seconds=0.25,
    )

    cards = library.list_skills()
    assert [card.ref for card in cards] == [latest, talk]
    kick = next(card for card in cards if card.ref == latest)
    assert kick.description == "Kick a remembered melee target."
    assert kick.inputs["target"]["description"] == "Visible target name."
    assert kick.tags == ("combat", "interrupt")
    assert kick.metrics.successes == 1
    assert library.latest("kick").ref == latest
    assert [card.ref for card in library.find_skills("remembered melee")] == [latest]
    assert [
        card.ref for card in library.find_skills("remembered melee", include_unmatched=True)
    ] == [
        latest,
        talk,
    ]
    assert [card.ref for card in library.find_skills(tags=("social",))] == [talk]
    assert [card.ref for card in library.find_skills("missing words")] == [latest, talk]


def test_skill_input_schema_validation_reports_specific_errors(tmp_path):
    async def run(_context):
        return SkillResult("done")

    library = SkillLibrary(tmp_path / "skills.sqlite", {"v1": lambda _: Skill("scout", run)})
    ref = SkillRef("scout", "1")
    library.save(
        ref,
        "v1",
        defaults={"mode": "careful"},
        input_schema={
            "heading": {
                "type": "string",
                "required": True,
                "enum": ["N", "S"],
            },
            "yards": {
                "type": "integer",
                "required": True,
                "minimum": 10,
                "maximum": 70,
            },
            "spell": {"type": "integer", "required": False, "minimum": 1},
            "mode": {"type": "string"},
            "note": {"type": ["string", "null"]},
        },
    )
    assert library.validate_inputs(ref, {"heading": "N", "yards": 20}) == {
        "heading": "N",
        "yards": 20,
    }
    supplied = {"heading": "N", "yards": 20, "spell": None, "mode": None, "note": None}
    assert library.validate_inputs(ref, supplied) == {"heading": "N", "yards": 20, "note": None}
    _, args = library.resolve(ref, supplied)
    assert args == {"heading": "N", "yards": 20, "mode": "careful", "note": None}
    for inputs, message in (
        ({"heading": "N"}, "missing required"),
        ({"heading": "E", "yards": 20}, "choose one of"),
        ({"heading": "N", "yards": 5}, "below its minimum"),
        ({"heading": "N", "yards": 80}, "above its maximum"),
        ({"heading": "N", "yards": True}, "expected integer"),
        ({"heading": "N", "yards": None}, "expected integer"),
        ({"heading": "N", "yards": 20, "extra": None}, "unknown inputs"),
        ({"heading": "N", "yards": 20, "extra": 1}, "unknown inputs"),
    ):
        with pytest.raises(ValueError, match=message):
            library.validate_inputs(ref, inputs)


def test_empty_skill_schema_rejects_inputs_but_legacy_skills_remain_unrestricted(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {"wait": lambda _: None})
    legacy, current = SkillRef("wait", "1"), SkillRef("wait", "2")
    library.save(legacy, "wait")
    library.save(current, "wait", input_schema={})
    assert library.validate_inputs(legacy, {"delay": 5}) == {"delay": 5}
    assert library.validate_inputs(current, {}) == {}
    with pytest.raises(ValueError, match="unknown inputs"):
        library.validate_inputs(current, {"delay": 5})


def test_skill_metadata_changes_require_a_new_revision(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {"v1": lambda _: None})
    old = SkillRef("goto", "2")
    library.save(old, "v1", description="Approach a visible target.")
    with pytest.raises(ValueError, match="already saved"):
        library.save(old, "v1", description="Approach or search for a target.")
    new = SkillRef("goto", "3")
    library.save(new, "v1", description="Approach or search for a target.")
    assert library.latest("goto").ref == new


def test_saved_attempt_statuses_are_classified_without_counting_unstarted_skills(tmp_path):
    async def scenario():
        player = ObservedPlayer()
        saved = SkillRef("probe", "1")
        second = SkillRef("probe", "2")

        async def probe(context):
            mode = context.inputs.get("mode", "done")
            if mode == "raise":
                raise ValueError("bad skill input")
            if mode == "hang":
                await asyncio.Future()
            return SkillResult(mode)

        def bind(inputs):
            return Skill(
                "probe",
                probe,
                precondition=lambda snapshot, _: snapshot["eligible"],
                timeout=0.01 if inputs.get("mode") == "hang" else None,
            )

        path = tmp_path / "skills.sqlite"
        library = SkillLibrary(path, {"probe-v1": bind})
        for ref in (saved, second):
            library.save(ref, "probe-v1")
        scheduler = ReactionScheduler(player, {}, library=library)
        for mode in ("done", "progress", "needs_replan", "raise", "hang"):
            await scheduler.run(saved, mode=mode)

        player.eligible = False
        assert await scheduler.run(second) == SkillResult("needs_replan", "precondition")
        assert library.metrics(second) == SkillMetrics()
        player.eligible = True
        assert await scheduler.run(Skill("probe", probe, revision="2")) == SkillResult("done")
        assert library.metrics(second) == SkillMetrics()
        bound, inputs = library.resolve(second, {})
        assert await scheduler.run(bound, **inputs) == SkillResult("done")

        reopened = SkillLibrary(path, {})
        assert reopened.metrics(saved) == SkillMetrics(successes=1, failures=3, progress=1)
        assert reopened.metrics(second) == SkillMetrics(successes=1)
        assert [(row.outcome, row.reason) for row in reopened.history(saved, limit=2)] == [
            ("failure", "skill_timeout"),
            ("failure", "bad skill input"),
        ]
        [recorded] = reopened.history(second)
        reopened.record_outcome(
            second,
            recorded.attempt_id,
            recorded.outcome,
            reason=recorded.reason,
            duration_seconds=recorded.duration_seconds,
        )
        assert reopened.metrics(second) == SkillMetrics(successes=1)

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_preemption_and_resumption_record_distinct_attempts(tmp_path):
    async def scenario():
        player = ObservedPlayer()
        started = asyncio.Event()
        ref = SkillRef("travel", "1")
        attempts = 0

        async def travel(_context):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    raise RuntimeError("cleanup after revocation") from None
            return SkillResult("done")

        async def defend(_context):
            return SkillResult("done")

        library = SkillLibrary(
            tmp_path / "skills.sqlite",
            {
                "travel-v1": lambda _: Skill(
                    "travel", travel, interruptible=True, restart_on_interrupt=True
                )
            },
        )
        library.save(ref, "travel-v1")
        scheduler = ReactionScheduler(
            player,
            {},
            (Reaction("danger", ("attacked",), lambda *_: True, Skill("defense", defend)),),
            library=library,
        )
        async with asyncio.TaskGroup() as tasks:
            run = tasks.create_task(scheduler.run(ref))
            await started.wait()
            player.journal.record("attacked")
        assert run.result() == SkillResult("done")
        assert library.metrics(ref) == SkillMetrics(successes=1, interruptions=1)
        success, interruption = library.history(ref)
        assert interruption.reason == "preempted"
        assert interruption.attempt_id != success.attempt_id
        assert {
            row["attempt_id"]
            for row in scheduler.trace
            if row.get("skill") == "travel" and "attempt_id" in row
        } == {success.attempt_id, interruption.attempt_id}

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_authored_watch_sees_full_state_and_events_and_pins_children(tmp_path):
    class Player(ObservedPlayer):
        def snapshot(self, *, radius=50):
            return {
                **super().snapshot(),
                "character": {"guid": "self"},
                "nearby": [{"level": 5}, {"level": 5}] if radius is None else [],
            }

    async def scenario():
        player = Player()
        child_started = asyncio.Event()
        effects = []

        async def travel(context):
            effects.append(context.inputs["heading"])
            child_started.set()
            try:
                await asyncio.Future()
            finally:
                effects.append("travel_stopped")

        async def newer_travel(_):
            pytest.fail("the authored revision must use its pinned child")

        async def retreat(_):
            effects.append("retreated")
            return SkillResult("done")

        implementations = {
            "travel_v1": lambda _: Skill("travel", travel),
            "travel_v2": lambda _: Skill("travel", newer_travel),
            "retreat": lambda _: Skill("retreat", retreat),
        }
        library = SkillLibrary(tmp_path / "authored.sqlite", implementations)
        library.save(
            SkillRef("travel", "1"),
            "travel_v1",
            input_schema={
                "heading": {"type": "string", "required": True},
            },
        )
        library.save(SkillRef("retreat", "1"), "retreat", input_schema={})
        definition = {
            "name": "watch_while_moving",
            "description": "Move with a check on observations.",
            "input_schema": {"heading": {"type": "string", "required": True}},
            "body": [
                {
                    "call": {
                        "skill": "travel",
                        "inputs": {"heading": {"get": ["inputs", "heading"]}},
                    },
                    "watch": {
                        "when": {
                            "all": [
                                {
                                    "eq": [
                                        {"get": ["event", "data", "target"]},
                                        {"get": ["snapshot", "character", "guid"]},
                                    ]
                                },
                                {
                                    "ge": [
                                        {
                                            "count": [
                                                {"get": ["snapshot", "nearby"]},
                                                {"eq": [{"get": ["item", "level"]}, 5]},
                                            ]
                                        },
                                        2,
                                    ]
                                },
                            ]
                        },
                        "then": [
                            {"call": {"skill": "retreat", "inputs": {}}},
                            {"return": {"status": "needs_replan", "reason": "route unsafe"}},
                        ],
                    },
                }
            ],
        }
        ref = library.publish_authored(definition)
        assert library.publish_authored(definition) == ref
        library.save(
            SkillRef("travel", "2"),
            "travel_v2",
            input_schema={
                "heading": {"type": "string", "required": True},
            },
        )
        reopened = SkillLibrary(tmp_path / "authored.sqlite", implementations)
        assert [card.ref for card in reopened.authored_cards()] == [ref]
        scheduler = ReactionScheduler(player, {}, library=reopened)
        action = asyncio.create_task(scheduler.run(ref, heading="S"))
        try:
            async with asyncio.timeout(2):
                await child_started.wait()
                player.journal.record("attack_started", target="someone-else")
                player.journal.record("chat", chat_type="whisper", target="self")
                player.journal.record("attack_started", target="self")
                assert await action == SkillResult("needs_replan", "route unsafe")
        finally:
            if not action.done():
                action.cancel()
                await asyncio.gather(action, return_exceptions=True)
        assert effects == ["S", "travel_stopped", "retreated"]
        [trigger] = [row for row in scheduler.trace if row["kind"] == "child_watch_matched"]
        assert trigger["trigger_sequence"] == 3
        assert reopened.metrics(SkillRef("travel", "1")).interruptions == 1
        assert reopened.metrics(ref).failures == 1

    asyncio.run(scenario())


def test_authored_revision_rejects_executable_source_and_builtin_shadowing(tmp_path):
    library = SkillLibrary(tmp_path / "authored.sqlite", {"travel": lambda _: None})
    library.save(SkillRef("travel", "1"), "travel", input_schema={})
    definition = {
        "name": "travel",
        "description": "Try to replace a built-in.",
        "input_schema": {},
        "body": [{"return": {"status": "done", "reason": "complete"}}],
    }
    with pytest.raises(ValueError, match="cannot replace"):
        library.publish_authored(definition)
    definition.update(name="unknown_instruction", body=[{"exec": "open('secret')"}])
    with pytest.raises(ValueError, match=r"body\[0\] must contain call, if, or return"):
        library.publish_authored(definition)


def test_authored_skill_can_handle_failed_child_using_its_result(tmp_path):
    async def scenario():
        player = ObservedPlayer()

        async def blocked(_):
            return SkillResult("needs_replan", "route blocked")

        library = SkillLibrary(
            tmp_path / "authored.sqlite",
            {
                "blocked": lambda _: Skill("blocked", blocked),
            },
        )
        library.save(SkillRef("blocked", "1"), "blocked", input_schema={})
        ref = library.publish_authored(
            {
                "name": "handle_blocked_route",
                "description": "Handle a blocked child.",
                "input_schema": {},
                "body": [
                    {
                        "call": {"skill": "blocked", "inputs": {}},
                        "on_failure": [
                            {
                                "if": {"eq": [{"get": ["result", "reason"]}, "route blocked"]},
                                "then": [
                                    {
                                        "return": {
                                            "status": "needs_replan",
                                            "reason": "choose another route",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        )
        scheduler = ReactionScheduler(player, {}, library=library)
        assert await scheduler.run(ref) == SkillResult("needs_replan", "choose another route")

    asyncio.run(scenario())


def test_author_retries_when_episode_guidance_is_missing():
    evidence = {"kind": "death", "events": [{"kind": "unit_changed", "health": 0}]}
    program = {
        "name": "pause_unsafe_travel",
        "description": "Pause travel when the route is unsafe.",
        "input_schema": {},
        "body": [{"return": {"status": "needs_replan", "reason": "Route unsafe."}}],
    }
    guidance = {
        "episode_observation": "The character's health reached zero while travelling.",
        "when_to_use": "An unsafe route is visible.",
        "how_to_use": "Call to pause travel while choosing another route.",
    }

    class Backend:
        async def complete(self, messages):
            assert json.loads(messages[1]["content"])["evidence"] == evidence
            if len(messages) == 2:
                return ModelReply(json.dumps(program))
            assert "guidance" in messages[-1]["content"]
            return ModelReply(json.dumps({**program, "guidance": guidance}))

    definition = asyncio.run(
        author_skill(Backend(), goal="Travel safely", evidence=evidence, skills=[])
    )
    assert definition["guidance"] == guidance
