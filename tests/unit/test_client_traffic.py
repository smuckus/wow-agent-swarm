"""Synthetic VMaNGOS log samples, with deliberately distinct server and client clocks."""

import json
import struct

import pytest

from wowswarm.client import packets
from wowswarm.evaluation.client_traffic import compare, compare_movement, messages, runs

HEADER = struct.pack("<3sHH40x", b"PKT", 0x201, 5875)
GUID = (0xF130 << 48) | (1569 << 24) | 73


def record(op, body=b"", server=False, ms=0):
    payload = op.to_bytes(2 if server else 4, "little") + body
    return struct.pack("<BIII", 255 if server else 0, 1234, ms, len(payload)) + payload


def move(op, stamp, x, received):
    return record(op, struct.pack("<IIffffI", 0, stamp, x, 0, 0, 0.25, 0), ms=received)


def test_different_clocks_and_turn_methods():
    path = HEADER + move(181, 100, 0, 500) + move(238, 600, 3.5, 998) + move(183, 1100, 7, 1500)
    headless = path + move(218, 1150, 7, 1550)
    native = path + move(188, 1150, 7, 1550) + move(190, 1650, 7, 2050)
    result = compare_movement(headless, native)
    assert result["native"]["runs"] == result["headless"]["runs"]
    assert result["native"]["runs"][0]["turn"] == 0.25
    assert result["headless"]["yards"] == 7
    assert result["headless"]["forward_ms"] == 1000
    assert result["headless"]["median_arrival_interval_ms"] == 498
    assert result["headless"]["runs"][0]["client_intervals_ms"] == [500]
    assert result["max_stop_error_yd"] == 0


def test_counts_exact_creatures_without_reporting_their_guids():
    q = record(packets.CMSG_QUESTGIVER_STATUS_QUERY, struct.pack("<Q", GUID))
    other = record(packets.CMSG_QUESTGIVER_STATUS_QUERY, struct.pack("<Q", GUID + 1))
    data = HEADER + q + move(181, 100, 0, 50) + q + other + move(183, 900, 5.6, 850)
    result = compare_movement(data, data)["headless"]
    assert result["unique_givers"] == 2
    assert result["queried_entries"] == {"before": [1569], "during": [1569, 1569]}
    assert str(GUID) not in json.dumps(result)


def test_bucket_target_status_by_server_teleport_only():
    boundary = record(packets.MSG_MOVE_TELEPORT_ACK, server=True)
    query = record(packets.CMSG_QUESTGIVER_STATUS_QUERY, struct.pack("<Q", GUID))
    status = record(0x183, struct.pack("<QI", GUID, 7), server=True)
    phase = boundary + record(packets.MSG_MOVE_TELEPORT_ACK)
    result = compare(
        HEADER + phase + phase + query + status, HEADER + phase + query + status + phase, 1569
    )
    assert result["native"]["phases"][0]["target_status"] == ["reward2"]
    assert result["headless"]["phases"][0]["status_queries"] == 0
    assert result["headless"]["phases"][1]["status_queries"] == 1
    assert sum(result["request_deltas"][0]["extra_native"].values()) == 1
    with pytest.raises(ValueError):
        compare(HEADER + phase, HEADER + phase + phase, 1569)


@pytest.mark.parametrize("data", [b"", HEADER[:-1], HEADER + b"x", HEADER + record(181)[:-1]])
def test_corrupt_capture(data):
    with pytest.raises(ValueError):
        list(messages(data))


def test_missing_stop_is_not_a_shorter_run():
    with pytest.raises(ValueError):
        runs(HEADER + move(181, 0, 0, 0))
