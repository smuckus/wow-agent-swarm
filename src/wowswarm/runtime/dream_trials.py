"""Connect a sleeping reviewer to the private skill library and live trial lifecycle."""

from collections.abc import Awaitable, Callable
from hashlib import sha256
from pathlib import Path

from .dream_cycle import DreamCycle, DreamFleet
from .library import SkillLibrary
from .replay_protocol import SkillRef


class DreamTrials:
    """One private program. The caller supplies a sandbox and a sequence-level evaluator."""

    def __init__(self, path: Path, name: str, initial: str, validate: Callable[[str], None]):
        self.name = name
        self.validate = validate
        self.library = SkillLibrary(path, {})
        self.validate(initial)
        self.library.save_artifact(SkillRef(name, "initial"), initial)

    def current(self, *, released_only=False):
        ref = self.library.latest(self.name, released_only=released_only).ref
        source = self.library.artifact(ref)
        self.validate(source)
        return ref, source

    async def sleep(
        self,
        episode: str,
        fleet: DreamFleet,
        propose: Callable[[str], Awaitable[str | None]],
        *,
        start: int,
        seconds=3600,
        warning_seconds=0,
    ):
        """Freeze at most one proposal across restarts. A proposal never executes in review."""

        async def review(agent, _start, _end):
            if self.library.trial_for_episode(episode):
                return
            if self.current()[0] != self.current(released_only=True)[0]:
                raise ValueError("Finish the previous live trial before another dream")
            parent, source = self.current()
            candidate = await propose(source)
            if candidate is None:
                return
            self.validate(candidate)
            if source == candidate or self.current()[0] != parent:
                raise ValueError("Unchanged draft or stale incumbent")
            digest = sha256((episode + "\0" + candidate).encode()).hexdigest()
            self.library.save_artifact(SkillRef(agent, digest), candidate, episode=episode)

        cycle = DreamCycle(fleet, review, seconds=seconds, warning_seconds=warning_seconds)
        return await cycle.run([self.name], start)

    def result(self, episode: str) -> dict | None:
        """Recover a committed assessment even if the process died before journal export."""
        ref = self.library.trial_for_episode(episode)
        if not ref or ref.name != self.name:
            return None
        result = self.library.latest_assessment(ref)
        if result is None:
            return None
        status = self.library.trial_status(ref)
        return dict(result, status=status, promoted=status == "accepted")

    def conclude(self, episode, ref, *, changed, improved, comparison):
        """One attempt spans a whole comparison. Death counts live in both arms' scores."""
        if type(changed) is not int or changed < 0 or type(improved) is not bool:
            raise ValueError("Expected a decision count and comparison outcome")
        if not episode or self.library.trial_for_episode(episode) != ref or ref.name != self.name:
            raise ValueError("Wrong trial")
        if self.library.trial_status(ref) == "pending" and self.current()[0] != ref:
            raise ValueError("Stale trial")
        verdict = "unexercised" if not changed else "improved" if improved else "not_improved"
        return self.library.assess_trial(
            ref,
            episode,
            died=False,
            failed=not changed,
            proof={"changed_decisions": changed} if changed else None,
            assessment=dict(comparison, verdict=verdict, changed_decisions=changed),
        )
