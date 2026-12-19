from copy import deepcopy

import pytest

from wowswarm.reference import GameManual, load_manual

REQUIRED_ENTRIES = {
    "items_inventory_equipment",
    "trainers_talents",
    "professions_recipes",
    "gathering_nodes",
    "mail",
    "auction_house",
    "flight_paths",
    "boats_zeppelins_trams",
    "portals_instances",
    "innkeepers_hearthstones",
    "road_signs_landmarks",
    "party_say_trade",
}


def test_manual_is_version_locked_and_all_entries_have_provenance():
    manual = load_manual()

    assert isinstance(manual, GameManual)
    assert manual.version == "1.12.1"
    assert manual.interface_version == 5875
    assert manual.sources and all(source.version for source in manual.sources)
    assert REQUIRED_ENTRIES.issubset(manual.entry_ids)
    assert manual.categories()["travel"] >= 4

    for entry_id in manual.entry_ids:
        result = manual.get(entry_id)
        assert result["found"] is True
        entry = result["entry"]
        assert entry["title"] and entry["summary"] and entry["body"]
        assert entry["sources"]
        assert all(source["version"] for source in entry["sources"])


def test_search_returns_compact_ranked_summaries_and_get_returns_mechanics():
    manual = load_manual()

    search = manual.search("Hearthstone cooldown")
    assert search["version"] == "1.12.1"
    assert search["interface_version"] == 5875
    assert search["matches"][0]["id"] == "innkeepers_hearthstones"
    assert "mechanics" not in search["matches"][0]

    entry = manual.get("innkeepers_hearthstones")
    assert entry["found"] is True
    assert entry["entry"]["mechanics"]["hearthstone_cast_seconds"] == 10
    assert entry["entry"]["mechanics"]["hearthstone_cooldown_minutes"] == 60
    assert any(source["id"] == "client-5875" for source in entry["entry"]["sources"])

    travel = manual.search("zeppelin schedule route", category="travel")
    assert travel["matches"][0]["id"] == "boats_zeppelins_trams"
    assert all(match["category"] == "travel" for match in travel["matches"])


def test_manual_is_read_only_and_rejects_unknown_or_invalid_requests():
    manual = load_manual()
    first = manual.get("auction_house")
    expected = deepcopy(first)

    first["entry"]["mechanics"]["faction_house_cut_percent"] = 0
    first["entry"]["body"].append("mutated")
    assert manual.get("auction_house") == expected

    missing = manual.get("not_a_real_entry")
    assert missing == {
        "found": False,
        "version": "1.12.1",
        "interface_version": 5875,
        "reason": "unknown_entry",
        "entry_id": "not_a_real_entry",
    }
    assert manual.get("")["reason"] == "invalid_entry_id"
    with pytest.raises(ValueError, match="limit"):
        manual.search("hearthstone", limit=0)
    assert manual.search("hearthstone", limit=20, category="none")["matches"] == []


def test_manual_excludes_live_world_details_and_specific_travel_data():
    manual = load_manual()
    parts = []
    for entry_id in manual.entry_ids:
        entry = manual.get(entry_id)["entry"]
        parts.extend((entry["summary"], *entry["body"], *entry["limitations"]))
    text = "\n".join(parts).casefold()

    for forbidden in (
        "goldshire",
        "sentinel hill",
        "stormwind",
        "crossroads",
    ):
        assert forbidden not in text
    assert "node spawn positions" in text
