from wowswarm.client.journal import Journal
from wowswarm.dashboard.server import validate_lifecycle
from wowswarm.runtime.character_history import CharacterHistory


def test_character_history_recovers_observed_counts_and_breaks_route_at_teleports(tmp_path):
    guid = "0x000000000000002A"
    journal = Journal(tmp_path / "client.jsonl")
    history = CharacterHistory(42)

    def position(x):
        return {"x": x, "y": 0}

    journal.record("entered_world", guid=guid, map=0, position=position(0))
    journal.record("unit_changed", guid=guid, health=50)
    journal.record("move_sample", position=position(25))
    journal.record("unit_changed", guid=guid, health=0)
    journal.record("unit_changed", guid=guid, health=0)
    journal.record("spirit_released")
    journal.record("teleported", map=1, position=position(200))
    journal.record("resurrected")
    journal.record("quest_rewarded")
    first = history.update(journal)
    assert first["scope"] == "journal"
    assert first["counts"]["deaths"] == first["counts"]["corpse_releases"] == 1
    assert first["counts"]["quest_rewards"] == 1
    assert first["distance_yards"] == 25
    assert first["route"][1][4] != first["route"][2][4]
    assert history.update(journal) == first

    journal.close()
    reconnected = Journal(journal.path)
    reconnected.record("entered_world", guid=guid, map=1, position=position(800))
    reconnected.record("unit_changed", guid=guid, health=10)
    reconnected.record("unit_changed", guid=guid, health=0)
    updated = history.update(reconnected)
    assert updated["counts"]["deaths"] == 2
    assert updated["distance_yards"] == 25
    assert updated == CharacterHistory(42).update(reconnected)
    assert validate_lifecycle({"character_history": updated})["character_history"] == updated
    reconnected.close()
