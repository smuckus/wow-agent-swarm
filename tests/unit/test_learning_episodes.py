import asyncio
import json

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.runtime.episodes import LearningEpisodes


class Player:
    def __init__(self):
        self.journal = Journal()
        self.alive = True

    def snapshot(self):
        return {
            "character": {"alive": self.alive, "guid": "player"},
            "event_sequence": self.journal.sequence,
        }

    def observe_events(self, kinds, *, after):
        return ObservationStream(self.journal, kinds, after, 32)

    def events(self, *, after):
        return self.journal.query(after=after)


def test_action_cycle_ignores_forward_progress_and_resets_after_proof(tmp_path):
    player = Player()
    episodes = LearningEpisodes(player, tmp_path, "Make a potion")

    def record(action, x=0):
        episodes.record_attempt(
            {"action": action, "args": {}, "position": [x, 0]}, player.snapshot()
        )

    for x in range(0, 100, 20):
        record("follow_road", x)
    assert not list(tmp_path.iterdir())

    for action in ("buy", "craft", "buy", "craft", "buy", "craft"):
        record(action)
    [path] = tmp_path.glob("*action_cycle.json")
    assert [step["action"] for step in json.loads(path.read_text())["cycle"]] == [
        "buy",
        "craft",
        "buy",
        "craft",
    ]

    episodes.verified_progress({"item": 118, "count": 1})
    for action in ("buy", "craft", "buy"):
        record(action)
    assert len(list(tmp_path.iterdir())) == 1
    record("craft")
    assert len(list(tmp_path.iterdir())) == 2


def test_death_and_idle_are_captured_while_no_action_completes(tmp_path):
    async def scenario():
        player = Player()
        episodes = LearningEpisodes(player, tmp_path, "Reach a landmark", idle_seconds=0.01)
        async with episodes.watch():
            await asyncio.sleep(0.03)
            assert len(list(tmp_path.glob("*no_verified_progress.json"))) == 1
            player.alive = False
            with player.journal.packet("SMSG_UPDATE_OBJECT"):
                player.journal.record("unit_changed", guid="player", health=0)
                player.journal.record("unit_changed", guid="player", health=0)
            await asyncio.sleep(0.02)
            [death] = tmp_path.glob("*death.json")
            assert json.loads(death.read_text())["events"][-1]["health"] == 0
            assert len(list(tmp_path.glob("*no_verified_progress.json"))) == 1

    asyncio.run(scenario())
