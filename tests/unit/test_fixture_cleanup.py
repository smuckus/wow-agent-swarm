"""Test value must be disposed of even when another teardown check fails (R28)."""

import conftest
import pytest

from wowswarm.config import ServerSettings


def test_referee_failure_does_not_skip_temporary_account_cleanup(monkeypatch):
    commands = []

    class GM:
        def execute(self, command):
            commands.append(command)

    def referee(*args):
        pytest.fail("movement violation")

    monkeypatch.setattr(conftest, "_check_movement_referee", referee)
    fixture = conftest.temp_account.__wrapped__(GM(), lambda *args: [], ServerSettings())
    create = next(fixture)
    names = [create(), create()]
    with pytest.raises(pytest.fail.Exception, match="movement violation"):
        next(fixture)
    assert [c for c in commands if c.startswith("account delete ")] == [
        f"account delete {name}" for name in names
    ]
