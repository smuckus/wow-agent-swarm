"""The process fleet opens one private socket per call. Only a grant permits sending a prompt."""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpx

from .backend import InferenceUnavailable
from .broker import CHAT, MAX_BODY, MAX_CALL, address

# Only native chat uses this transport. Dashboard requests stay on the normal network.
transport = ContextVar("fleet_chat", default=None)


class Reply(httpx.AsyncByteStream):
    def __init__(self, reader):
        self.reader = reader

    async def __aiter__(self):
        try:
            while chunk := await self.reader.read(65536):
                yield chunk
        except OSError as exc:
            raise httpx.ReadError("broker disconnected") from exc


class ChatTransport(httpx.AsyncBaseTransport):
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.activity = None

    async def handle_async_request(self, request):
        if request.method != "POST" or str(request.url) != CHAT:
            raise httpx.UnsupportedProtocol("the fleet broker only accepts local Ollama chat")
        if self.activity is None:
            raise httpx.ProtocolError("one chat per broker turn")
        data = json.dumps([self.activity, json.loads(request.content)]).encode() + b"\n"
        self.activity = None
        if len(data) > MAX_BODY:
            raise httpx.ProtocolError("chat exceeds broker request limit")
        try:
            self.writer.write(data)
            await self.writer.drain()
            status = await self.reader.readline()
            if not status:
                raise httpx.ReadError("broker closed before Ollama responded")
            return httpx.Response(int(status), stream=Reply(self.reader))
        except OSError as exc:
            raise httpx.ReadError("broker disconnected") from exc


async def connect(directory, activity_path):
    import fcntl

    directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    with address(directory) as path:
        for attempt in range(100):
            try:
                return await asyncio.open_unix_connection(path)
            except (FileNotFoundError, ConnectionRefusedError):
                if attempt == 0:
                    with (directory / "launch.lock").open("a") as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            pass
                        else:
                            await asyncio.create_subprocess_exec(
                                sys.executable,
                                "-m",
                                "wowswarm.inference.broker",
                                str(directory),
                                *([str(activity_path)] if activity_path else []),
                                start_new_session=True,
                                pass_fds=(lock.fileno(),),
                                stdin=asyncio.subprocess.DEVNULL,
                                stdout=asyncio.subprocess.DEVNULL,
                                stderr=asyncio.subprocess.DEVNULL,
                            )
                await asyncio.sleep(0.05)
    raise InferenceUnavailable("fleet inference broker unavailable")


@asynccontextmanager
async def request(directory, activity_path, owner, lane, timeout):
    try:
        reader, writer = await connect(directory, activity_path)
    except OSError as exc:
        raise InferenceUnavailable("cannot connect to fleet broker") from exc
    try:
        writer.write(json.dumps([owner, lane, min(timeout, MAX_CALL)]).encode() + b"\n")
        try:
            if await reader.readline() != b"ready\n":
                raise InferenceUnavailable("broker lost while waiting for admission")
        except OSError as exc:
            raise InferenceUnavailable("broker connection lost") from exc
        yield ChatTransport(reader, writer)
    finally:
        writer.close()
