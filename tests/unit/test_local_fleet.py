"""Timing is measured after the write, in the context of ongoing movement only."""

from types import SimpleNamespace

import pytest

from wowswarm.client import packets
from wowswarm.evaluation.local_fleet import MovementProbe


def body(timestamp, flags=packets.MOVEFLAG_FORWARD):
    return packets.MovementInfo(1, 2, 3, 4, timestamp, flags).pack()


def test_turn_resets_clock_and_stop_excludes_stationary_gap():
    events = []
    probe = MovementProbe(events.append)
    probe.sent(packets.MSG_MOVE_START_FORWARD, body(1000), 1_000_000_000)
    probe.sent(packets.MSG_MOVE_SET_FACING, body(1300), 1_300_000_000)
    probe.sent(packets.MSG_MOVE_HEARTBEAT, body(1807), 1_807_321_000)
    probe.sent(packets.MSG_MOVE_STOP, body(2000, 0), 2_000_000_000)
    probe.sent(packets.MSG_MOVE_SET_FACING, body(5000, 0), 5_000_000_000)
    probe.sent(packets.MSG_MOVE_START_FORWARD, body(8000), 8_000_000_000)
    probe.sent(packets.MSG_MOVE_STOP, body(9010, 0), 9_010_000_000)
    assert [event["kind"] for event in events] == ["turn", "heartbeat", "stop", "stop"]
    assert [event["late_ms"] for event in events] == [0, 7.321, 0, 510]
    assert [event["client_gap_ms"] for event in events] == [300, 507, 193, 1010]


def test_measurement_preserves_packets_and_resets_on_teleport_and_reconnect():
    events, writes = [], []
    probe = MovementProbe(events.append)
    first = SimpleNamespace(send=lambda *args: writes.append(args))
    probe.attach(first)
    first.send(packets.MSG_MOVE_START_FORWARD, body(2**32 - 100))
    first.send(packets.MSG_MOVE_HEARTBEAT, body(400))
    assert events[0]["client_gap_ms"] == 500
    first.send(packets.MSG_MOVE_TELEPORT_ACK, b"ack")
    first.send(packets.MSG_MOVE_START_FORWARD, body(5000))
    second = SimpleNamespace(send=lambda *args: writes.append(args))
    probe.attach(second)
    second.send(packets.MSG_MOVE_START_FORWARD, body(6000))
    assert len(events) == 1
    assert len(writes) == 5
    assert writes[1] == (packets.MSG_MOVE_HEARTBEAT, body(400))
    assert writes[2] == (packets.MSG_MOVE_TELEPORT_ACK, b"ack")


def test_failed_send_is_not_recorded():
    events = []

    def send(opcode, data):
        if opcode == packets.MSG_MOVE_HEARTBEAT:
            raise ConnectionError

    conn = SimpleNamespace(send=send)
    MovementProbe(events.append).attach(conn)
    conn.send(packets.MSG_MOVE_START_FORWARD, body(100))
    with pytest.raises(ConnectionError):
        conn.send(packets.MSG_MOVE_HEARTBEAT, body(600))
    assert not events


def test_fleet_referee_scopes_combined_verdict_to_one_warning(tmp_path):
    import runpy
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "summarize-local-fleet.py"
    report = runpy.run_path(str(script))
    log = tmp_path / "Anticheat.log"
    line = "1970-01-01 00:01:00 (guid 100, name Test, map 0) Cheat "
    log.write_text(
        line
        + "SkippedHeartbeats(Tick:2)/SkippedHeartbeats(Total:10), Penalty: \n"
        + line
        + "Botting(Tick:1), Penalty: \n"
        + line.replace("100,", "101,")
        + "SkippedHeartbeats(Tick:2), Penalty: \n"
        + line.replace("Test", "Someone")
        + "SkippedHeartbeats(Tick:2), Penalty: \n"
        + line.replace("00:01:00", "00:02:00")
        + "SkippedHeartbeats(Tick:2), Penalty: \n"
    )
    warnings = report["referee"](log, [dict(guid=100, name="Test")], 58, 64)
    assert warnings["heartbeat_lines"] == warnings["movement_lines"] == 1
    assert warnings["by_character"] == {"Test": 1}
    assert report["distribution"]([]) == {"count": 0}
    assert report["distribution"](range(1, 101))["p95"] == 95


def test_disk_guard_checks_host_and_guest(tmp_path, monkeypatch):
    from pathlib import Path

    from wowswarm.evaluation import local_fleet

    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.setattr(Path, "is_mount", lambda p: p == Path("/mnt/c"))
    free = {tmp_path: 30, Path("/mnt/c"): 20}
    monkeypatch.setattr(local_fleet.shutil, "disk_usage", lambda p: SimpleNamespace(free=free[p]))
    assert local_fleet.low_space_volume(tmp_path, 20) is None
    assert local_fleet.low_space_volume(tmp_path, 21) == Path("/mnt/c")
    assert local_fleet.low_space_volume(tmp_path, 31) == tmp_path
