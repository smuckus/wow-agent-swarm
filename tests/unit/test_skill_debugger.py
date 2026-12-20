import asyncio
import json
import shutil
from types import SimpleNamespace

import pytest

from wowswarm.cli import main
from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.runtime import (
    ReactionScheduler,
    SandboxError,
    SkillDebugger,
    SkillLibrary,
    SkillRef,
    SkillResult,
    SkillSource,
)

pytestmark = pytest.mark.skipif(shutil.which("bwrap") is None, reason="requires bubblewrap")


def test_replay_cannot_read_host_state_or_open_network_connections(tmp_path, monkeypatch, capsys):
    host_file = tmp_path / "host-only"
    host_file.write_text("debugger test marker")
    monkeypatch.setenv("WOWSWARM_REPLAY_TEST_HOST", "live")

    source = SkillSource("""
import os
import socket
import subprocess

async def run(context):
    if os.environ.get("WOWSWARM_REPLAY_TEST_HOST") is None:
        try:
            open(context.inputs["path"])
        except FileNotFoundError:
            print("host file absent")
        try:
            socket.socket()
        except PermissionError:
            print("network disabled")
        try:
            subprocess.run(["/python/bin/python", "-V"])
        except PermissionError:
            print("process creation disabled")
    return SkillResult("needs_replan", "test failure")
""")
    library, attempt = asyncio.run(record_failure(tmp_path, source, path=str(host_file)))
    report = SkillDebugger(library).replay(attempt)
    assert report.matched
    assert report.log.splitlines() == [
        "host file absent",
        "network disabled",
        "process creation disabled",
    ]
    assert main(["replay-skill", str(tmp_path / "skills.sqlite"), attempt]) == 0
    assert json.loads(capsys.readouterr().out)["attempt_id"] == attempt


def test_unrecorded_replay_action_diverges_without_dispatching(tmp_path, monkeypatch):
    monkeypatch.setenv("WOWSWARM_REPLAY_TEST_HOST", "live")
    source = SkillSource("""
import os

async def run(context):
    if os.environ.get("WOWSWARM_REPLAY_TEST_HOST") is None:
        await context.action("say", "this operation was not recorded")
    return SkillResult("needs_replan", "test failure")
""")
    library, attempt = asyncio.run(record_failure(tmp_path, source))
    report = SkillDebugger(library).replay(attempt)
    assert not report.matched
    assert "received action" in report.detail


def test_debugger_fails_closed_without_isolation(tmp_path, monkeypatch):
    source = SkillSource("""
async def run(context):
    return SkillResult("needs_replan", "test failure")
""")
    library, attempt = asyncio.run(record_failure(tmp_path, source))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(SandboxError, match="requires Linux and bubblewrap"):
        SkillDebugger(library).replay(attempt)


def test_replay_preserves_action_exceptions_and_pins_the_revision(tmp_path):
    async def record():
        journal = Journal()
        player = SimpleNamespace(
            snapshot=lambda: {"state_version": 1, "event_sequence": 1},
            observe_events=lambda kinds, *, max_pending: ObservationStream(
                journal, kinds, after=None, max_pending=max_pending
            ),
        )
        path = tmp_path / "skills.sqlite"
        source = SkillSource('async def run(context):\n    await context.action("probe")')
        ref = SkillRef("test", "1")
        library = SkillLibrary(path, {"test": source})
        library.save(ref, "test")

        async def probe():
            raise ValueError("recorded rejection")

        result = await ReactionScheduler(player, {"probe": probe}, library=library).run(ref)
        assert result == SkillResult("needs_replan", "skill_error")
        [failure] = library.history(ref)
        return path, ref, failure.attempt_id

    path, ref, attempt = asyncio.run(record())
    changed = SkillLibrary(
        path, {"test": SkillSource('async def run(context):\n    return SkillResult("done")')}
    )
    with pytest.raises(ValueError, match="already saved"):
        changed.save(ref, "test")
    with pytest.raises(ValueError, match="does not match"):
        changed.resolve(ref, {})
    report = SkillDebugger(changed).replay(attempt)
    assert report.matched
    assert report.outcome == {
        "kind": "skill_failed",
        "error": "ValueError",
        "reason": "recorded rejection",
    }


async def record_failure(tmp_path, source, **inputs):
    journal = Journal()
    player = SimpleNamespace(
        snapshot=lambda **_: {"state_version": 1, "event_sequence": 1},
        observe_events=lambda kinds, *, max_pending: ObservationStream(
            journal, kinds, after=None, max_pending=max_pending
        ),
    )
    library = SkillLibrary(tmp_path / "skills.sqlite", {"test": source})
    ref = SkillRef("test", "1")
    library.save(ref, "test")
    assert await ReactionScheduler(player, {}, library=library).run(ref, **inputs) == SkillResult(
        "needs_replan", "test failure"
    )
    [failure] = library.history(ref)
    return library, failure.attempt_id
