import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.runtime.encounters import EncounterContext, EncounterRecorder

CONTACT = EncounterContext("contact", 2, 1, 0.61, 0.74, "traversed")
APPROACH = replace(CONTACT, phase="approach", health_fraction=0.90)
RECOVERY = replace(CONTACT, phase="recovery", health_fraction=0, resource_fraction=0)


def view(*, alive=True, combat=False, attackers=(), x=15):
    return {
        "character": {
            "guid": "player",
            "alive": alive,
            "ghost": not alive,
            "in_combat": combat,
            "health": 90 if alive else 0,
            "max_health": 100,
            "mana": 75,
            "map_id": 1,
            "position": {"x": x, "y": 5, "z": 3},
        },
        "nearby": [{"guid": unit, "target": "player", "alive": True} for unit in attackers],
    }


def incoming(attacker, sequence):
    return {
        "kind": "melee",
        "attacker": attacker,
        "target": "player",
        "damage": 4,
        "sequence": sequence,
    }


def saved(recorder):
    with closing(sqlite3.connect(recorder.path)) as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT payload FROM encounters")]


def new_recorder(directory, **options):
    return EncounterRecorder(directory, clearance_seconds=2, followup_seconds=15, **options)


def test_whole_encounter_records_route_pull_death_and_useful_recovery(tmp_path):
    async def scenario():
        recorder = new_recorder(tmp_path)
        recorder.observe(view(), now=0)
        route = [[15, 5, 3], [19, 7, 3]]
        recorder.record_choice(APPROACH, "proceed", target="lead", route=route, now=0)
        recorder.observe(view(combat=True, attackers=["lead"], x=19), [incoming("lead", 1)], now=2)
        recorder.record_choice(CONTACT, "fight", target="lead", now=3)
        reinforcement = incoming("reinforcement", 2)
        recorder.observe(
            view(combat=True, attackers=["lead", "reinforcement"], x=20),
            [reinforcement, reinforcement],
            now=4,
        )
        recorder.record_choice(CONTACT, "retreat", route=[[15, 5, 3]], now=5)
        death = {"kind": "unit_changed", "guid": "player", "health": 0, "sequence": 3}
        premature = recorder.episode_summary(view(alive=False), now=6)
        assert premature["deaths"] == 1
        assert premature["attacker_count"] == 2
        assert premature["additional_attacker_count"] == 1
        assert premature["choices"][0]["context"]["phase"] == "approach"
        assert premature["choices"][-1]["tactic"] == "retreat"
        recorder.observe(view(alive=False), [death, death], now=6)
        assert recorder.episode_summary(view(alive=False), now=6)["id"] == premature["id"]
        recorder.observe(
            view(alive=False),
            [{"kind": "unit_changed", "guid": "player", "health": 1, "sequence": 4}],
            now=7,
        )
        recorder.record_choice(RECOVERY, "reclaim", target="corpse", now=8)
        recorder.observe(view(), [{"kind": "resurrected", "sequence": 5}], now=12)
        receipt = {"kind": "crafted", "recipe": 7, "sequence": 6}
        recorder.observe(view(), [receipt, receipt], now=16)

        contextual = recorder.episode_summary(view(), now=17)
        assert contextual["outcome"] == "returned_to_work"
        assert contextual["progress"][0]["kind"] == "crafted"
        assert contextual["id"] == premature["id"]
        assert recorder.episode_summary(view(), now=30) == {}
        assert recorder.episode_summary(view(alive=False), now=17) == {}
        newcomer = view()
        newcomer["character"]["guid"] = "different-player"
        recorder.observe(newcomer, now=18)
        assert recorder.episode_summary(newcomer, now=18) == {}

        await recorder.flush()
        [record] = saved(recorder)
        assert [row["tactic"] for row in record["choices"]] == [
            "proceed",
            "fight",
            "retreat",
            "reclaim",
        ]
        assert record["choices"][0]["route"] == route
        assert record["choices"][0]["target"] == "lead"
        assert record["first_observed_attack"]["attacker"] == "lead"
        assert record["contact_position_and_resources"]["position"]["x"] == 19
        assert record["initial_attackers"] == ["lead"]
        assert record["additional_attackers"] == {"reinforcement": 4}
        assert [death["at"] for death in record["deaths"]] == [6]
        assert record["resurrections"] == [12]
        assert record["clearance_at"] == 12
        assert record["returned_to_work"]
        assert record["progress"] == [
            {"kind": "crafted", "evidence": {"recipe": 7, "sequence": 6}, "at": 16}
        ]

        assert record["choices"][1]["superseded"]
        assert record["choices"][1]["damage_taken"] == 4

    asyncio.run(scenario())


def test_watcher_records_between_actions_and_preserves_them_on_reload(tmp_path):
    class Player:
        def __init__(self):
            self.journal = Journal()
            self.snapshot_state = view()

        def snapshot(self):
            return {
                **self.snapshot_state,
                "journal_id": self.journal.id,
                "event_sequence": self.journal.sequence,
            }

        def observe_events(self, kinds, *, after, max_pending):
            return ObservationStream(self.journal, kinds, after, max_pending)

        def events(self, kinds, *, after):
            return self.journal.query(kinds, after=after)

    async def scenario():
        recorder = new_recorder(tmp_path)
        player = Player()
        async with recorder.watch(player):
            recorder.record_choice(APPROACH, "proceed", target="lead")
            player.journal.record("attack_started", attacker="lead", target="player")
            player.snapshot_state = view(alive=False)
            player.journal.record("unit_changed", guid="player", health=0)
            player.journal.record("unit_changed", guid="player", health=0)
            async with asyncio.timeout(1):
                while recorder.summary()["active"]["death_count"] == 0:
                    await asyncio.sleep(0.001)
        [record] = saved(recorder)
        assert record["outcome"] == "session_ended"
        assert not record["progress_known"]
        assert record["survival_known"]
        assert len(record["deaths"]) == 1
        assert record["first_observed_attack"]["target"] == "player"
        fresh = new_recorder(tmp_path)
        await fresh.load()
        assert fresh.summary()["recent"] == recorder.summary()["recent"]
        assert fresh.summary()["completed"] == 1

    asyncio.run(scenario())


def test_reload_bounds_preview_and_preserves_the_full_archive(tmp_path):
    async def scenario():
        recorder = new_recorder(tmp_path)
        for i in range(10):
            recorder.observe(view(combat=True), now=100 * i)
            recorder.record_choice(CONTACT, "fight", target=str(i), now=100 * i + 1)
            recorder.observe(view(), now=100 * i + 3)
            recorder.observe(view(), [{"kind": "xp_gained", "total_exp": i + 1}], now=100 * i + 6)
        await recorder.flush()
        fresh = new_recorder(tmp_path)
        await fresh.load()
        assert fresh.summary()["completed"] == 10
        assert len(fresh.summary()["recent"]) == 6
        assert len(saved(fresh)) == 10

    asyncio.run(scenario())
