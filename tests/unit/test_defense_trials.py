import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.client.client import ClientError
from wowswarm.client.journal import Journal
from wowswarm.player import PlayerAPI
from wowswarm.runtime import ReactionScheduler, Skill, SkillLibrary, SkillRef, SkillResult
from wowswarm.runtime import hypothesis as hypothesis_runtime
from wowswarm.runtime.defense_trials import DefenseTrials
from wowswarm.runtime.episodes import LearningEpisodes
from wowswarm.runtime.skill_workspace import SkillWorkspace

_HYPOTHESIS = {
    "claim": "Clear combat and survive the retreat.",
    "evidence": {"kind": "sustained_escape"},
    "metric": "completion",
    "minimum_improvement": 1,
}
_STARTER = SkillRef("retreat", "1")


class DefenseFixture:
    def __init__(self, directory):
        self.audit = []
        self.attacker = "0x01"
        self.in_combat = True
        self.extra_attacker = False
        self.sync_available = True
        self.candidate_error = False
        self.fight_calls = []
        self.journal = Journal()

        async def sync():
            if not self.sync_available:
                raise ClientError("No fresh server observation")

        self.player = PlayerAPI(
            SimpleNamespace(
                journal=self.journal, conn=object(), me=object(), closed=asyncio.Event(), sync=sync
            )
        )
        self.player.snapshot = self.snapshot

        async def retreat(_):
            return SkillResult("needs_replan", "Combat did not clear.")

        async def scout(_):
            if self.candidate_error:
                raise TimeoutError
            self.in_combat = False
            return SkillResult("done", "Moved clear.")

        async def fight(ctx):
            self.fight_calls.append(ctx.inputs["target"])
            return SkillResult("done", "Fight finished.")

        self.library = SkillLibrary(
            directory / "skills.sqlite",
            {
                "retreat": lambda _: Skill("retreat", retreat),
                "move_by_bearing": lambda _: Skill("move_by_bearing", scout),
                "fight": lambda _: Skill("fight", fight),
            },
        )
        self.library.save(_STARTER, "retreat", input_schema={})
        self.library.save(SkillRef("move_by_bearing", "1"), "move_by_bearing", input_schema={})
        self.library.save(
            SkillRef("fight", "1"),
            "fight",
            input_schema={"target": {"type": "string", "required": True}},
        )
        workspace = SkillWorkspace(directory / "workspace.git", self.library)
        draft = {
            "name": "retreat",
            "description": "Use a short fallback movement if the starter is blocked.",
            "input_schema": {},
            "body": [
                {
                    "call": {"skill": "retreat", "inputs": {}},
                    "on_failure": [{"call": {"skill": "move_by_bearing", "inputs": {}}}],
                }
            ],
            "hypothesis": _HYPOTHESIS,
        }
        trial = workspace.prepare([draft], "retreat", "blocked-retreat")
        self.library.publish_workspace(trial.programs, trial.entry, episode="blocked-retreat")
        self.candidate = trial.entry
        self.episodes = LearningEpisodes(self.player, directory / "episodes", "Disengage")
        self.scheduler = ReactionScheduler(self.player, {}, library=self.library)
        self.adapter = DefenseTrials(self.library, self.player, self.publish, self.episodes)

    def publish(self, kind, **data):
        self.audit.append({"kind": kind, **data})

    def snapshot(self, **_):
        attacker = {
            "guid": self.attacker,
            "type": "creature",
            "entry": 6,
            "level": 3,
            "alive": True,
            "in_combat": self.in_combat,
            "target": "0xA" if self.in_combat else None,
            "static_faction_reaction": "hostile",
            "distance": 7,
        }
        return {
            "character": {
                "guid": "0xA",
                "alive": True,
                "in_combat": self.in_combat,
                "map_id": 0,
                "position": {"x": 1, "y": 1, "z": 0},
                "level": 3,
                "health": 80,
                "max_health": 100,
            },
            "nearby": [attacker, {**attacker, "guid": "0x04"}]
            if self.extra_attacker
            else [attacker],
            "journal_id": self.journal.id,
            "event_sequence": self.journal.sequence,
            "state_version": self.journal.state_version,
        }

    def dispatches(self):
        return [row for row in self.audit if row["kind"] == "local_tactic"]


def test_local_retreat_samples_starter_then_accepts_comparable_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 0)

    async def scenario():
        defense = DefenseFixture(tmp_path)
        await defense.adapter.run(defense.scheduler, "retreat", {})
        [first] = defense.dispatches()
        assert first["revision"] == _STARTER.revision
        assert first["selection"] == "no_comparable_starter"
        assert defense.library.latest_assessment(defense.candidate) is None
        defense.attacker = "0x02"

        assert (await defense.adapter.run(defense.scheduler, "retreat", {})).status == "done"
        assert defense.dispatches()[-1]["revision"] == defense.candidate.revision
        assert defense.library.trial_status(defense.candidate) == "accepted"
        assessment = defense.library.latest_assessment(defense.candidate)
        assert assessment["starter_attempt"] == first["step_id"]
        assert assessment["verdict"] == "improved"
        assert assessment["candidate_evidence"]["outcome"] == "sustained"
        assert defense.episodes.active_attempt is None
        assert any(row["kind"] == "local_result" and row["trace"] for row in defense.audit)

    asyncio.run(scenario())


def test_changed_comparison_and_missing_witness_protect_the_starter_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 0)

    async def scenario():
        defense = DefenseFixture(tmp_path)
        await defense.adapter.run(defense.scheduler, "retreat", {})
        defense.extra_attacker = True
        await defense.adapter.run(defense.scheduler, "retreat", {})
        assert defense.dispatches()[-1]["selection"] == "no_comparable_starter"
        defense.extra_attacker = False
        assert defense.library.latest_assessment(defense.candidate) is None

        defense.sync_available = False
        await defense.adapter.run(defense.scheduler, "retreat", {})
        assert defense.library.trial_status(defense.candidate) == "pending"
        assert (
            defense.library.latest_assessment(defense.candidate)["verdict"]
            == "missing_candidate_evidence"
        )
        defense.in_combat = True
        await defense.adapter.run(defense.scheduler, "retreat", {})
        assert defense.dispatches()[-1]["selection"] == "starter_fallback"
        assert defense.dispatches()[-1]["revision"] == _STARTER.revision

    asyncio.run(scenario())


def test_local_trial_does_not_wait_for_escape_proof_while_in_combat(tmp_path, monkeypatch):
    monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 60)

    async def scenario():
        defense = DefenseFixture(tmp_path)
        await asyncio.wait_for(defense.adapter.run(defense.scheduler, "retreat", {}), timeout=1)
        defense.candidate_error = True
        result = await asyncio.wait_for(
            defense.adapter.run(defense.scheduler, "retreat", {}), timeout=1
        )
        assert result.status == "needs_replan"
        assert defense.library.trial_status(defense.candidate) == "rejected"
        assert defense.library.latest_assessment(defense.candidate)["verdict"] == "execution_failed"
        await defense.adapter.run(defense.scheduler, "retreat", {})
        assert defense.dispatches()[-1]["selection"] == "starter_fallback"

    asyncio.run(scenario())


def test_local_adapter_never_attempts_unrelated_skills_or_rebinds_fight(tmp_path):
    async def scenario():
        defense = DefenseFixture(tmp_path)

        with pytest.raises(ValueError, match="not a local defense skill"):
            await defense.adapter.run(defense.scheduler, "move_by_bearing", {})
        stale = await defense.adapter.run(defense.scheduler, "fight", {"target": "0xDEAD"})
        assert stale.status == "needs_replan"
        assert not defense.dispatches()
        assert not defense.fight_calls
        result = await defense.adapter.run(defense.scheduler, "fight", {"target": defense.attacker})
        assert result.status == "done"
        assert defense.dispatches()[-1]["args"] == {"target": defense.attacker}
        assert defense.fight_calls == [defense.attacker]

    asyncio.run(scenario())


def test_matching_pack_does_not_disable_a_defense_trial(tmp_path, monkeypatch):
    monkeypatch.setattr(hypothesis_runtime, "ESCAPE_WINDOW_SECONDS", 0)

    async def scenario():
        defense = DefenseFixture(tmp_path)
        defense.extra_attacker = True
        for _ in range(2):
            await defense.adapter.run(defense.scheduler, "retreat", {})
        assert defense.dispatches()[-1]["revision"] == defense.candidate.revision

    asyncio.run(scenario())
