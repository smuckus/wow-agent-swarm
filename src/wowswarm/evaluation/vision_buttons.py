"""Small, screen-only controller for a dedicated graphical test client."""

import asyncio
import io
import os

from PIL import Image


async def send(process, command):
    process.stdin.write((command + "\n").encode())
    await process.stdin.drain()
    if (await asyncio.wait_for(process.stdout.readline(), 6)).strip() != b"done":
        raise RuntimeError("Window closed or rejected input")


async def capture(process):
    # One fresh sample per inference, with no game key or screenshot files.
    async with asyncio.timeout(5):
        process.stdin.write(b"frame\n")
        await process.stdin.drain()
        size = int.from_bytes(await process.stdout.readexactly(4), "little")
        if not 0 < size <= 2_000_000:
            raise ValueError("Invalid window frame length")
        frame = await process.stdout.readexactly(size)
    with Image.open(io.BytesIO(frame)) as image:
        if image.format != "PNG" or image.size != (800, 600):
            raise ValueError("Unexpected client frame")
        if not image.convert("RGB").getbbox():
            raise ValueError("Blank client frame")
    return frame


async def drive(process, output, click_to_move=False):
    from .button_policy import trial

    frame = await capture(process)
    (output / "start.png").write_bytes(frame)
    broadcast = os.getenv("WOWSWARM_BUTTON_BROADCAST") == "1"
    if broadcast:
        await send(process, "broadcast")
    await trial(process, output, broadcast, click_to_move)
