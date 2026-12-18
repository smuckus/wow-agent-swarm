"""The sandboxed policy runtime, against an offline client (no server needed)."""

import asyncio
import subprocess
import sys

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.policy import GameAPI, Limits, run_policy, start_policy
from wowswarm.policy.runtime import SANDBOX


def run(source, **options):
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.quests[7] = {"title": "Known"}
    g = GameAPI(client)
    return asyncio.run(run_policy(g, source, **options)), client


def test_finished_policy_reports_result_logs_and_failed_actions():
    report, client = run(
        """
from collections import Counter

async def policy(g, n):
    print("starting", n)
    result = await g.attack(999)
    g.log(result["reason"])
    await g.sleep(0.01)
    return {"quests": g.quests, "letters": dict(Counter("aab"))}
""",
        params={"n": 3},
    )
    assert report.reason == "finished"
    assert report.result == {"quests": {7: {"title": "Known"}}, "letters": {"a": 2, "b": 1}}
    assert report.logs == ["starting 3", "not_visible"]
    assert report.failed_actions == [
        {"action": "attack", "args": [999], "result": "failed", "reason": "not_visible"}
    ]
    # Policy output also lands in the client's journal (R25).
    assert [e["message"] for e in client.journal.query(["policy_log"])] == report.logs


def test_policy_runtime_exposes_vendor_discovery_and_sell_item():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player")
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        fields={F.UNIT_NPC_FLAGS: 16388, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(3, 0, 0),
        name="Vendor",
    )
    g = GameAPI(client)
    report = asyncio.run(
        run_policy(
            g,
            """
async def policy(g):
    vendor = g.nearest(is_vendor=True, radius=5)
    repairer = g.nearest(can_repair=True, radius=5)
    result = await g.sell_item('0x4000000000000010', vendor=vendor)
    repair = await g.repair_items(vendor=repairer)
    return {
        'visible': [unit['name'] for unit in g.visible_vendors],
        'repairers': [unit['name'] for unit in g.visible_repairers],
        'vendor': vendor,
        'repairer': repairer,
        'sale': result,
        'repair': repair,
    }
""",
        )
    )
    assert report.reason == "finished"
    assert report.result["visible"] == ["Vendor"]
    assert report.result["repairers"] == ["Vendor"]
    assert report.result["vendor"]["is_vendor"] is True
    assert report.result["repairer"]["can_repair"] is True
    assert report.result["sale"]["reason"] == "item_not_in_bag"
    assert report.result["repair"]["result"] == "nothing_to_repair"


def test_errors_show_only_the_policys_own_traceback():
    report, _ = run("async def policy(g):\n    x = 1\n    return x / 0\n")
    assert report.reason == "error"
    assert 'File "<policy>", line 3, in policy' in report.error
    assert "return x / 0" in report.error
    assert "ZeroDivisionError" in report.error
    assert "sandbox.py" not in report.error


def test_invalid_arguments_are_failed_actions_with_details():
    report, _ = run("async def policy(g):\n    return await g.attack()\n")
    assert report.reason == "finished"
    assert report.failed_actions[0]["reason"] == "invalid_arguments"
    assert "guid" in report.failed_actions[0]["detail"]


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        ("import os\nasync def policy(g): pass\n", "import of 'os'"),
        ("from json import codecs\nasync def policy(g): pass\n", None),
        ("async def policy(g):\n    return g._client\n", "'_client'"),
        ("async def policy(g):\n    return ().__class__\n", "'__class__'"),
        ("async def policy(g):\n    return __builtins__\n", "'__builtins__'"),
        ("async def policy(g):\n    open('x')\n", "open()"),
        ("async def policy(g):\n    return getattr(g, 'x')\n", "getattr()"),
        ("async def policy(g):\n    eval('1')\n", "eval()"),
        (
            "def gen():\n    yield\nasync def policy(g):\n    return gen().gi_frame\n",
            "'gi_frame'",
        ),
        ("def policy(g):\n    pass\n", "async def policy"),
        ("async def policy(g)\n", "syntax error"),
    ],
)
def test_unsafe_or_invalid_policies_are_rejected_or_fail(source, problem):
    report, _ = run(source)
    assert report.reason == "error"
    if problem:
        assert "policy rejected" in report.error and problem in report.error
    else:  # submodules are not part of the module proxies
        assert "ImportError" in report.error


def test_runaway_policies_are_stopped():
    report, _ = run("async def policy(g):\n    await g.sleep(30)\n", timeout=0.5)
    assert report.reason == "timeout" and report.duration < 5
    report, _ = run(
        "async def policy(g):\n    while True:\n        pass\n",
        limits=Limits(cpu_seconds=1, timeout=20),
    )
    assert report.reason == "timeout" and "CPU" in report.detail
    report, _ = run("async def policy(g):\n    return [0] * 10**9\n")
    assert report.reason == "error" and "MemoryError" in report.error


def test_system_exit_is_a_policy_error():
    report, _ = run("async def policy(g):\n    raise SystemExit(3)\n")
    assert report.reason == "error" and "SystemExit" in report.error


def test_policy_can_observe_its_remaining_time_budget():
    report, _ = run(
        "async def policy(g):\n"
        "    before = g.time_remaining\n"
        "    await g.sleep(0.05)\n"
        "    return {'before': before, 'after': g.time_remaining}\n",
        timeout=5,
    )
    assert report.reason == "finished"
    assert 0 < report.result["after"] < report.result["before"] <= 5


def test_interrupt_ends_the_policy_and_keeps_its_logs():
    async def scenario():
        g = GameAPI(HeadlessClient(ServerSettings(), "test", "test"))
        policy = await start_policy(
            g, "async def policy(g):\n    g.log('waiting')\n    await g.sleep(30)\n"
        )
        await asyncio.sleep(0.5)
        policy.interrupt("a /say was heard")
        return await policy.wait()

    report = asyncio.run(scenario())
    assert report.reason == "interrupted" and report.detail == "a /say was heard"
    assert report.logs == ["waiting"]


def test_log_volume_is_capped():
    report, _ = run(
        "async def policy(g):\n    for i in range(50):\n        print(i)\n",
        limits=Limits(max_log_lines=10),
    )
    assert len(report.logs) == 10 and report.dropped_logs == 40


def test_policy_process_cannot_open_files_sockets_or_processes():
    code = (
        f"import sys; sys.path.insert(0, {str(SANDBOX.parent)!r}); import sandbox\n"
        "import os, socket\n"
        "sandbox._limit(5, 256)\n"
        "for attempt in (lambda: open('/etc/hostname'), socket.socket, os.pipe, os.fork):\n"
        "    try:\n"
        "        attempt()\n"
        "        print('allowed')\n"
        "    except OSError:\n"
        "        print('blocked')\n"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == ["blocked"] * 4
