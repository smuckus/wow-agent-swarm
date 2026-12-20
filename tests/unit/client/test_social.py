import asyncio

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import Position, WorldObject
from wowswarm.client.social import CMSG_ACCEPT_TRADE
from wowswarm.config import ServerSettings


class Connection:
    def __init__(self):
        self.sent = []

    def send(self, opcode, body=b""):
        self.sent.append((opcode, body))

    async def drain(self):
        pass


def test_accept_trade_uses_the_client_tracked_revision_and_keeps_stale_check_internal():
    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        client.guid = 1
        client.position = Position(0, 0, 0)
        client.objects.objects[2] = WorldObject(2, "player", position=Position(1, 0, 0))
        client.conn = Connection()
        client._new_trade(2, "open")
        stale_revision = client.trade["revision"]
        client._trade["revision"] = stale_revision + 1

        assert (await client.accept_trade(stale_revision))["reason"] == "offer_changed"

        async def sync(timeout=5):
            del timeout
            client._trade_reply = "trade_accept"

        client.sync = sync
        assert await client.accept_trade() == {"result": "accepted"}
        assert client.conn.sent == [(CMSG_ACCEPT_TRADE, b"\x01\x00\x00\x00")]

    asyncio.run(scenario())
