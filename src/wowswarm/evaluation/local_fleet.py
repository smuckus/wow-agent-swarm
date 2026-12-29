"""Process-isolated local adventuring and movement measurements."""

import asyncio
import json
import os
import shutil
import struct
import time
from collections.abc import Callable
from pathlib import Path

from wowswarm.client import packets
from wowswarm.client.client import HEARTBEAT_INTERVAL_S, ClientError, HeadlessClient
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference.admission import ProcessSocialAdmission
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry

MOVES = {
    packets.MSG_MOVE_START_FORWARD: "start",
    packets.MSG_MOVE_HEARTBEAT: "heartbeat",
    packets.MSG_MOVE_SET_FACING: "turn",
    packets.MSG_MOVE_STOP: "stop",
}


def low_space_volume(root: Path, reserve: int = 16 << 30) -> Path | None:
    """WSL can run out of backing storage while ext4 still has free blocks."""
    volumes = [root]
    if os.getenv("WSL_DISTRO_NAME") and Path("/mnt/c").is_mount():
        volumes.append(Path("/mnt/c"))
    return next((v for v in volumes if shutil.disk_usage(v).free < reserve), None)


class MovementProbe:
    """Timestamp successful transport writes. A turn restarts the heartbeat clock."""

    def __init__(self, emit: Callable):
        self.emit = emit
        self.last = None

    def attach(self, conn):
        self.last = None
        send = conn.send

        def measured(opcode, body=b""):
            send(opcode, body)
            if opcode in MOVES:
                self.sent(opcode, body, time.monotonic_ns())
            elif opcode in (packets.MSG_MOVE_TELEPORT_ACK, packets.MSG_MOVE_WORLDPORT_ACK):
                self.last = None

        conn.send = measured

    def sent(self, opcode, body, now):
        flags, stamp = struct.unpack_from("<II", body)
        if self.last is not None:
            previous, client_ms = self.last
            gap_ms = (now - previous) / 1e6
            self.emit(
                dict(
                    end_ns=now,
                    kind=MOVES[opcode],
                    gap_ms=round(gap_ms, 3),
                    client_gap_ms=(stamp - client_ms) & 0xFFFFFFFF,
                    late_ms=round(max(0, gap_ms - 1000 * HEARTBEAT_INTERVAL_S), 3),
                )
            )
        self.last = (now, stamp) if flags & packets.MOVEFLAG_MASK_MOVING else None


class LocalOnly(QuestBaseline):
    async def _decide(self, *args, **kwargs):
        raise AssertionError("inference attempted in local benchmark")


async def _login(settings, account, password, names, race, cls, path, reconnect=False):
    for name in names:
        suffix = "-reconnect" if reconnect else ""
        client = HeadlessClient(
            settings, account, password, journal_path=path / f"{name}{suffix}.jsonl"
        )
        try:
            await client.connect()
            if not reconnect:
                await client.create_character(name, race, cls)
            await client.enter_world(name, race, cls)
            return client
        except ClientError as exc:
            await client.close()
            if reconnect or "NAME" not in str(exc):
                raise
        except BaseException:
            await client.close()
            raise
    raise RuntimeError("could not allocate character name")


async def _worker(pipe, settings, account, password, names, race, cls, path, duration):
    client = await _login(settings, account, password, names, race, cls, path)
    name, guid = client.character.name, client.guid
    planner = LocalQuestPlanner(sustained=True)
    inference_gate = ProcessSocialAdmission(path / ".social-admission")
    started = None
    task = None

    async def play():
        nonlocal client
        while True:
            async with AgentTelemetry.session(client, settings.dashboard_url) as telemetry:
                agent = LocalOnly(
                    PlayerAPI(client),
                    None,
                    None,
                    path / name,
                    "Reach level 10.",
                    local_planner=planner,
                    inference_admission=inference_gate,
                    survival=True,
                    predictive_mode="active",
                    hierarchical_search=True,
                    telemetry=telemetry,
                    death_budget=10000,
                    completion_check=lambda client=client: (
                        "Reached level 10"
                        if client.me and client.me.unit_stats()["level"] >= 10
                        else None
                    ),
                    memory_journal=client.journal.path,
                )
                if started is None:
                    if client.quest_log:
                        raise AssertionError("expected fresh character")
                    pipe.send(
                        dict(
                            kind="created",
                            name=name,
                            guid=guid,
                            pid=os.getpid(),
                            race=race,
                            cls=cls,
                        )
                    )
                    while started is None:
                        await asyncio.sleep(0.01)
                run = asyncio.create_task(agent.run(max_decisions=100000))
                disconnected = asyncio.create_task(client.closed.wait())
                try:
                    done, _ = await asyncio.wait(
                        (run, disconnected), return_when=asyncio.FIRST_COMPLETED
                    )
                    if run in done:
                        run.result()
                        pipe.send(dict(kind="goal", name=name))
                        return
                finally:
                    run.cancel()
                    disconnected.cancel()
                    await asyncio.gather(run, disconnected, return_exceptions=True)
            pipe.send(dict(kind="disconnect", name=name))
            await client.close()
            await asyncio.sleep(3)
            client = await _login(settings, account, password, [name], race, cls, path, True)
            assert client.guid == guid
            probe.attach(client.conn)
            pipe.send(dict(kind="reconnected", name=name))

    try:
        with (path / f"{name}.movement.jsonl").open("w") as stream:
            probe = MovementProbe(lambda row: print(json.dumps(row), file=stream))
            task = asyncio.create_task(play())
            try:
                while not pipe.poll():
                    if task.done():
                        task.result()
                        raise RuntimeError("agent stopped before start")
                    await asyncio.sleep(0.05)
                epoch = pipe.recv()
                await asyncio.sleep(max(0, epoch - time.monotonic()))
                if client.closed.is_set():
                    raise ConnectionError("lost connection before start")
                probe.attach(client.conn)
                cpu = time.process_time()
                started = time.monotonic()
                for second in range(1, duration + 1):
                    await asyncio.sleep(max(0, epoch + second - time.monotonic()))
                    if task.done():
                        task.result()
                    if second % 10 and second != duration:
                        continue
                    live = None
                    if not client.closed.is_set() and client.me:
                        sheet = client.me.character_sheet()
                        live = dict(
                            xp=sheet.get("xp") or 0,
                            level=client.me.unit_stats().get("level"),
                            next_xp=sheet.get("next_level_xp"),
                            position=client.position.rounded() if client.position else None,
                        )
                    pipe.send(
                        dict(
                            kind="sample",
                            name=name,
                            second=second,
                            live=live,
                            cpu=time.process_time() - cpu,
                            start=started,
                            elapsed=time.monotonic() - started,
                        )
                    )
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await client.close()


def worker(pipe, *args):
    """Entry point for a fresh interpreter, with its own loop and private runtime."""
    try:
        asyncio.run(_worker(pipe, *args))
        pipe.send(dict(kind="closed"))
    finally:
        pipe.close()


def resident_kib(pid):
    """Proportional resident memory apportions shared pages across all their users."""
    values = {}
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        if line.startswith(("Rss:", "Pss:")):
            key, value, _ = line.split()
            values[key] = int(value)
    return values["Rss:"], values["Pss:"]
