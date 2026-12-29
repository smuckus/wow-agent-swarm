"""Opt-in timed no-inference cohort. Run by itself with -n0 for CPU attribution."""

import json
import multiprocessing as mp
import os
import time
from dataclasses import replace
from multiprocessing.connection import wait

import pytest
from conftest import random_character_name

from wowswarm.evaluation.local_fleet import resident_kib, worker

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

STARTS = [
    ("human", "warrior"),
    ("dwarf", "hunter"),
    ("night_elf", "druid"),
    ("orc", "shaman"),
    ("undead", "mage"),
]


@pytest.mark.skipif(not os.getenv("WOWSWARM_LOCAL_FLEET_SECONDS"), reason="opt-in fleet benchmark")
def test_local_fleet(temp_account, settings, tmp_path, eventually, saveall):
    duration = int(os.environ["WOWSWARM_LOCAL_FLEET_SECONDS"])
    assert duration > 0

    count = int(os.getenv("WOWSWARM_LOCAL_FLEET_SIZE", "10"))
    assert count > 0
    if not settings.client_dir:
        pytest.skip("WOWSWARM_CLIENT_DIR is needed for the login integrity proof")
    print("Trial directory", tmp_path, flush=True)
    output = tmp_path / "fleet.jsonl"

    def record(kind, **data):
        row = dict(kind=kind, t=time.time(), **data)
        with output.open("a") as log:
            print(json.dumps(row, default=str), file=log)
        if kind not in {"sample", "memory"}:
            print(row, flush=True)

    def server(guids, live=None):
        def current(rows):
            if len(rows) != len(guids):
                return False
            for row in rows:
                stats = (live or {}).get(row["name"])
                if stats and (row["level"], row["xp"]) < (stats["level"], stats["xp"]):
                    return False
            return True

        ids = ",".join(["%s"] * len(guids))
        return eventually(
            "characters",
            f"""
          SELECT c.guid,c.name,c.level,c.xp,COUNT(q.quest) rewards,
                 GROUP_CONCAT(q.quest ORDER BY q.quest) quests
          FROM characters c LEFT JOIN character_queststatus q
          ON c.guid=q.guid AND q.rewarded=1
          WHERE c.guid IN ({ids}) GROUP BY c.guid,c.name,c.level,c.xp
        """,
            *guids,
            before=saveall,
            check=current,
            timeout=20,
        )

    context = mp.get_context("spawn")
    workers = {}
    fleet = {}
    # Only the parent owns the evaluator connections and disposable account fixture.
    client_settings = replace(settings, db_password="", admin_account="", admin_password="")
    issued = set()

    def next_name():
        while True:
            name = random_character_name()
            if name not in issued:
                issued.add(name)
                return name

    def receive(channel):
        try:
            return channel.recv()
        except EOFError:
            pytest.fail(f"worker {workers[channel].pid} exited unexpectedly")

    def launch():
        pending = set()
        deadline = time.monotonic() + 120 + count * 5
        while len(fleet) < count:
            while len(workers) < count and len(pending) < 6:
                race, cls = STARTS[len(workers) % len(STARTS)]
                account = temp_account()
                parent, child = context.Pipe()
                proc = context.Process(
                    target=worker,
                    args=(
                        child,
                        client_settings,
                        account,
                        "testpass",
                        [next_name() for _ in range(5)],
                        race,
                        cls,
                        tmp_path,
                        duration,
                    ),
                )
                proc.start()
                child.close()
                workers[parent] = proc
                pending.add(parent)
            if time.monotonic() > deadline:
                pytest.fail("worker startup timeout")
            for channel in wait(workers, timeout=1):
                row = receive(channel)
                assert row["kind"] == "created" and row["pid"] == workers[channel].pid
                record(**row)
                pending.remove(channel)
                fleet[row["name"]] = row["guid"]
        assert len(set(fleet.values())) == count

    def measure(guids):
        epoch = time.monotonic() + 1
        for pipe in workers:
            pipe.send(epoch)
        time.sleep(max(0, epoch - time.monotonic()))
        record("start", duration=duration, processes=count, epoch=epoch)
        active = set(workers)
        samples = {}
        peak = peak_pss = 0
        next_memory = 0.5
        last = 0
        while active:
            elapsed = time.monotonic() - epoch
            if elapsed > duration + 60:
                pytest.fail("worker shutdown timeout")
            if elapsed >= next_memory and elapsed < duration:
                memory = [resident_kib(proc.pid) for proc in workers.values()]
                rss, pss = map(sum, zip(*memory, strict=True))
                peak, peak_pss = max(peak, rss), max(peak_pss, pss)
                record("memory", elapsed=elapsed, rss_kib=rss, pss_kib=pss)
                next_memory += 2
            for channel in wait(active, timeout=0.1):
                row = receive(channel)
                if row["kind"] == "closed":
                    active.remove(channel)
                elif row["kind"] != "sample":
                    record(**row)
                else:
                    second = row["second"]
                    bucket = samples.setdefault(second, {})
                    bucket[row["name"]] = row
                    if len(bucket) == count:
                        samples.pop(second)
                        last = second
                        live = {n: r["live"] for n, r in bucket.items() if r["live"]}
                        cpu = sum(r["cpu"] for r in bucket.values())
                        record(
                            "sample",
                            elapsed=second,
                            cpu=cpu,
                            peak_kib=peak,
                            peak_pss_kib=peak_pss,
                            live=live,
                            start_skew_ms=max((r["start"] - epoch) * 1000 for r in bucket.values()),
                            max_elapsed=max(r["elapsed"] for r in bucket.values()),
                        )
                        if second % 300 == 0 and second < duration:
                            record("checkpoint", elapsed=second, rows=server(guids, live))
        assert last == duration and not samples
        record("stop", elapsed=duration, cpu=cpu)
        return live

    try:
        launch()
        guids = list(fleet.values())
        initial = server(guids)
        assert len(initial) == count and all(
            (r["level"], r["xp"], r["rewards"]) == (1, 0, 0) for r in initial
        )
        record("baseline", rows=initial)
        live = measure(guids)
        for proc in workers.values():
            proc.join(timeout=10)
            assert proc.exitcode == 0
        saved = server(guids, live)
        record("final", rows=saved)
        for name in fleet:
            with (tmp_path / name / "decisions.jsonl").open() as rows:
                kinds = {json.loads(line)["kind"] for line in rows}
            assert "local_plan" in kinds and "model_call" not in kinds
    finally:
        for channel, proc in workers.items():
            channel.close()
            if proc.is_alive():
                proc.terminate()
        for proc in workers.values():
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
                proc.join()
