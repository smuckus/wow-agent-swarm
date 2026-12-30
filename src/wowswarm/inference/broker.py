"""One local Ollama worker per fleet, with one turn per waiting character."""

import asyncio
import json
import logging
import os
import sys
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager, nullcontext
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

from wowswarm.dashboard import shared_model

CHAT = "http://127.0.0.1:11434/api/chat"
MAX_CALL = 155
MAX_BODY = 2**20


@contextmanager
def address(directory):
    # Linux limits Unix socket names to 107 bytes, even in long benchmark paths.
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        yield f"/proc/self/fd/{fd}/broker.sock"
    finally:
        os.close(fd)


class RoundRobin:
    """Keep the active character at the head until it yields, then rotate it."""

    def __init__(self):
        self.queues = OrderedDict()

    @asynccontextmanager
    async def turn(self, owner, reader):
        ready = asyncio.get_running_loop().create_future()
        queue = self.queues.setdefault(owner, deque())
        queue.append(ready)
        if len(self.queues) == len(queue) == 1:
            ready.set_result(None)
        try:
            if not ready.done():
                await until_closed(reader, asyncio.shield(ready))
            yield
        finally:
            served = ready.done() and not ready.cancelled()
            queue.remove(ready)
            if not queue:
                del self.queues[owner]
            elif served:
                self.queues.move_to_end(owner)
            if served and self.queues:
                next_up = next(iter(self.queues.values()))[0]
                if not next_up.done():
                    next_up.set_result(None)


async def until_closed(reader, operation):
    """Cancel queued work or the upstream HTTP call when its client goes away."""
    closed = asyncio.create_task(reader.read(1))
    work = asyncio.ensure_future(operation)
    try:
        done, _ = await asyncio.wait((closed, work), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        raise ConnectionError("request withdrawn")
    finally:
        for task in (closed, work):
            task.cancel()
        await asyncio.gather(closed, work, return_exceptions=True)


class Broker:
    def __init__(self, client, activity_path=None, observe=None):
        self.client = client
        self.activity_path = activity_path
        self.observe = observe
        self.rotation = RoundRobin()
        self.sequence = 0
        self.last_seen = time.monotonic()

    async def accept(self, reader, writer):
        record = None
        try:
            async with asyncio.timeout(5):
                owner, lane, timeout = json.loads(await reader.readline())
            if not isinstance(owner, str) or not 0 < len(owner) <= 64:
                return
            if lane not in ("social", "consultation") or not 0 < timeout <= MAX_CALL:
                return
            self.sequence += 1
            seq = f"{os.getpid()}-{self.sequence}"
            queued = time.monotonic()

            def record(event, **fields):
                if self.observe:
                    self.observe(
                        dict(t=time.time(), job=seq, agent=owner, lane=lane, event=event, **fields)
                    )

            record("queued")
            async with self.rotation.turn(owner, reader):
                started = time.monotonic()
                record("grant", wait=started - queued, contenders=len(self.rotation.queues))
                writer.write(b"ready\n")
                async with asyncio.timeout(timeout):
                    line = await reader.readline()
                    if not line:
                        record("withdrawn")
                        return
                    activity, body = json.loads(line)
                    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
                        return
                    status = nullcontext()
                    if self.activity_path and activity:
                        name, task, detail = activity
                        status = shared_model.reporting(
                            self.activity_path, name, body["model"], task, detail
                        )
                    record("dispatch", wait=started - queued)
                    with status:
                        code = await until_closed(reader, self.forward(body, writer))
                    record("finish", seconds=time.monotonic() - started, status=code)
        except (OSError, TimeoutError, ValueError, TypeError, httpx.HTTPError) as exc:
            if record is not None:
                record("error", error=type(exc).__name__)
        finally:
            writer.close()
            self.last_seen = time.monotonic()

    async def forward(self, body, writer):
        async with self.client.stream("POST", CHAT, json=body, timeout=None) as response:
            writer.write(f"{response.status_code}\n".encode())
            async for chunk in response.aiter_bytes():
                writer.write(chunk)
                await writer.drain()
            return response.status_code


async def serve(directory, activity_path):
    import fcntl

    os.umask(0o077)
    directory.mkdir(exist_ok=True, parents=True)
    with (directory / "broker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_NB | fcntl.LOCK_EX)
        except BlockingIOError:
            return
        logger = logging.getLogger("broker")
        logger.setLevel(logging.INFO)
        logger.addHandler(
            RotatingFileHandler(directory / "turns.jsonl", maxBytes=4_000_000, backupCount=2)
        )
        async with httpx.AsyncClient(trust_env=False) as client:
            broker = Broker(client, activity_path, lambda row: logger.info(json.dumps(row)))
            with address(directory) as path:
                server = await asyncio.start_unix_server(broker.accept, path=path, limit=MAX_BODY)
            async with server:
                while broker.rotation.queues or time.monotonic() - broker.last_seen < 300:
                    await asyncio.sleep(30)


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None))
