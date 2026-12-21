"""Test value must be disposed of even when another teardown check fails (R28)."""

import conftest
import pytest

from wowswarm.config import ServerSettings


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Cheat Botting(Total:54), Penalty: ", False),
        ("Cheat TeleportHack(Total:8), Penalty: ", True),
        ("Cheat Botting(Total:54)/TeleportHack(Total:8), Penalty: ", True),
        ("DesyncMs 0 DesyncDist 0 Cheats ", False),
    ],
)
def test_movement_referee_ignores_only_the_scripted_botting_heuristic(line, expected):
    assert conftest._physical_movement_cheat(line) is expected


def test_referee_failure_does_not_skip_temporary_account_cleanup(monkeypatch):
    commands = []

    class GM:
        def execute(self, command):
            commands.append(command)

    def referee(*args):
        pytest.fail("movement violation")

    monkeypatch.setattr(conftest, "_check_movement_referee", referee)
    fixture = conftest.temp_account.__wrapped__(
        GM(), lambda *args: [], ServerSettings(), lambda *args: []
    )
    create = next(fixture)
    names = [create(), create()]
    with pytest.raises(pytest.fail.Exception, match="movement violation"):
        next(fixture)
    assert [c for c in commands if c.startswith("account delete ")] == [
        f"account delete {name}" for name in names
    ]
