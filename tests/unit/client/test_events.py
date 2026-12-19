import asyncio
import threading

import pytest

from wowswarm.client.events import CallbackSubscription, ObservationGap, ObservationStream
from wowswarm.client.journal import Journal


def test_stream_replays_cursor_filters_chat_and_freezes_payloads():
    async def scenario():
        journal = Journal()
        first = journal.record("appeared", guid="first")
        with journal.packet("SMSG_MESSAGECHAT"):
            journal.record("chat", chat_type="whisper", message="hidden")
            chat = journal.record("chat", chat_type="say", items=[{"name": "hello"}])
        async with ObservationStream(journal, None, first["sequence"], 2) as stream:
            event = await anext(stream)
            assert event.sequence == chat["sequence"]
            assert event.state_version == chat["state_version"] == journal.state_version
            assert event.source == "SMSG_MESSAGECHAT"
            assert event.data["items"][0]["name"] == "hello"
            with pytest.raises(TypeError):
                event.data["items"][0]["name"] = "changed"
            journal.record("appeared", guid="next")
            assert (await anext(stream)).data["guid"] == "next"

    asyncio.run(scenario())


def test_slow_stream_reports_gap_and_can_resume_from_the_journal():
    async def scenario():
        journal = Journal(keep=2)
        async with ObservationStream(journal, None, None, 1) as stream:
            journal.record("first")
            journal.record("second")
            assert (await anext(stream)).kind == "first"
            with pytest.raises(ObservationGap) as caught:
                await anext(stream)
        async with ObservationStream(journal, None, caught.value.after, 1) as replay:
            assert (await anext(replay)).kind == "second"
        journal.record("third")
        with pytest.raises(ObservationGap):
            ObservationStream(journal, None, 0, 2)

    asyncio.run(scenario())


def test_blocked_sync_callback_does_not_block_peers_and_errors_are_local():
    async def scenario():
        journal = Journal()
        started = threading.Event()
        release = threading.Event()

        def blocked(event):
            started.set()
            if not release.wait(5):
                raise RuntimeError("callback was never released")
            raise ValueError(event.kind)

        async with ObservationStream(journal, None, None, 5) as stream:
            worker = CallbackSubscription(ObservationStream(journal, None, None, 5), blocked)
            journal.record("first")
            try:
                assert await asyncio.to_thread(started.wait, 3)
                journal.record("second")
                assert (await anext(stream)).kind == "first"
                assert (await anext(stream)).kind == "second"
            finally:
                release.set()
            with pytest.raises(ValueError, match="first"):
                await worker.wait()

    asyncio.run(scenario())
