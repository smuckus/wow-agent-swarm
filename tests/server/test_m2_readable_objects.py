"""Longrun readable-landmark baseline across Elwynn Forest and Westfall."""

import asyncio
import math
import os
from pathlib import Path

import pytest

from wowswarm.client.objects import F
from wowswarm.dashboard.areas import AreaLookup
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

LANDMARKS = (
    {
        "name": "Icecrown and the Frozen Throne",
        "anchor": (-9462.0, 16.0),
    },
    {
        "name": "The Last Guardian",
        "anchor": (-10636.0, 1176.0),
    },
)


def page_chain(query, first_page: int) -> list[dict]:
    chain = []
    seen = set()
    page_id = first_page
    while page_id:
        assert page_id not in seen, f"page chain loops at {page_id}"
        seen.add(page_id)
        rows = query(
            "mangos",
            "SELECT entry, text, next_page FROM page_text WHERE entry = %s",
            page_id,
        )
        assert rows, f"page_text entry {page_id} is missing"
        row = rows[0]
        chain.append(
            {
                "page_id": int(row["entry"]),
                "text": str(row["text"]),
                "next_page_id": int(row["next_page"]),
            }
        )
        page_id = int(row["next_page"])
    return chain


@pytest.fixture
def readable_landmarks(query, eventually, settings):
    landmarks = []
    for spec in LANDMARKS:
        anchor_x, anchor_y = spec["anchor"]
        rows = query(
            "mangos",
            "SELECT g.guid, g.id AS entry, g.map, g.position_x AS x, "
            "g.position_y AS y, g.position_z AS z, t.name, t.type, t.data0 AS first_page "
            "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
            "WHERE g.map = 0 AND t.name = %s AND t.type = 9 "
            "ORDER BY POW(g.position_x - %s, 2) + POW(g.position_y - %s, 2) LIMIT 1",
            spec["name"],
            anchor_x,
            anchor_y,
        )
        if not rows:
            pytest.skip(f"readable landmark {spec['name']!r} is missing")
        row = rows[0]
        chain = page_chain(query, int(row["first_page"]))
        landmarks.append(
            {
                "name": spec["name"],
                "map_id": int(row["map"]),
                "position": {
                    "x": float(row["x"]) + 1.5,
                    "y": float(row["y"]),
                    "z": float(row["z"]),
                },
                "page_chain": chain,
            }
        )

    first, second = landmarks
    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    start = first["position"]
    end = second["position"]
    try:
        path = nav.path(
            first["map_id"],
            (start["x"], start["y"], start["z"]),
            (end["x"], end["y"], end["z"]),
        )
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required: {exc}")
        pytest.skip(f"no navigation service: {exc}")
    if not path.found:
        reason = f"navigation service cannot reach the second landmark: {path.reason}"
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    assert path.length > 1000.0

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        rows = query("characters", "SELECT guid FROM characters WHERE name = %s", name)
        if not rows:
            raise AssertionError(f"character {name!r} was not created")
        # Keep the disposable character alive during the cross-zone walk without
        # changing any global server or economy setting (R28).
        query(
            "characters",
            "UPDATE characters SET level = 30, health = 65535, power1 = 65535, "
            "map = %s, position_x = %s, position_y = %s, position_z = %s WHERE name = %s",
            first["map_id"],
            start["x"],
            start["y"],
            start["z"],
            name,
        )

    lookup = (
        AreaLookup(Path(settings.data_dir) / "mangosd/extracted-data")
        if settings.data_dir
        else None
    )
    return {
        "landmarks": landmarks,
        "prepare": prepare,
        "lookup": lookup,
        "path_yards": path.length,
    }


async def wait_readable_object(player: PlayerAPI, name: str, *, radius: float = 15.0) -> dict:
    async with asyncio.timeout(15):
        while True:
            match = next(
                (
                    item
                    for item in player.snapshot(radius=radius)["nearby"]
                    if item.get("type") == "gameobject"
                    and item.get("gameobject_type") == 9
                    and item.get("name") == name
                ),
                None,
            )
            if match is not None:
                return match
            await asyncio.sleep(0.05)


async def verify_readable_chain(client, player: PlayerAPI, landmark: dict) -> str:
    observed = await wait_readable_object(player, landmark["name"])
    guid = int(observed["guid"], 16)
    chain = landmark["page_chain"]
    first = chain[0]

    result = await player.read_object(guid)
    assert result["result"] == "read", result
    assert result["object"] == observed["guid"]
    assert result["name"] == landmark["name"]
    assert result["page_id"] == first["page_id"]
    assert result["text"] == first["text"]
    assert result["next_page_id"] == first["next_page_id"]

    # Vanilla servers answer a page query with the whole page chain. Verify every
    # page received and cached, not merely the first response consumed by the call.
    assert await client.wait_until(
        lambda: all(page["page_id"] in client.page_texts for page in chain), timeout=5.0
    )
    for page in chain:
        assert client.page_texts[page["page_id"]] == page

    last = await player.read_page(chain[-1]["page_id"])
    assert last["result"] == "read"
    assert last["page_id"] == chain[-1]["page_id"]
    assert last["text"] == chain[-1]["text"]
    assert last["next_page_id"] == 0

    pages = [
        event for event in player.events(("page_text",)) if event.get("guid") == observed["guid"]
    ]
    assert [(event["page_id"], event["text"]) for event in pages] == [
        (page["page_id"], page["text"]) for page in chain
    ]
    assert any(
        event.get("guid") == observed["guid"] and event.get("name") == landmark["name"]
        for event in player.events(("readable_opened",))
    )
    snapshot = player.snapshot(radius=15)
    assert snapshot["page_texts"] == client.page_texts
    assert snapshot["readable"]["guid"] == observed["guid"]
    return observed["guid"]


def test_character_reads_travel_landmarks_and_inspects_state_across_zones(
    world, eventually, saveall, readable_landmarks
):
    lookup = readable_landmarks["lookup"]
    first_landmark, second_landmark = readable_landmarks["landmarks"]

    async def scenario(new_client):
        client = await new_client(
            class_="warrior", before_login=readable_landmarks["prepare"], gm_speed=4
        )
        player = PlayerAPI(client)
        initial = player.snapshot(radius=15)
        money_before = initial["character"]["money"]
        inventory_before = [
            (item["guid"], item["entry"], item["count"]) for item in initial["inventory"]
        ]

        await verify_readable_chain(client, player, first_landmark)

        start = client.position
        assert start is not None
        samples = []
        stop = False
        sample_interval = min(0.5, 5.0 / max(client.run_speed, 7.0))

        def observe() -> dict:
            position = client.position
            assert position is not None
            zone = None
            if lookup is not None:
                location = lookup.locate(0, {"x": position.x, "y": position.y})
                zone = location["zone"] if location else None
            health = int(client.me.fields.get(F.UNIT_HEALTH, 0)) if client.me is not None else 0
            return {
                "x": position.x,
                "y": position.y,
                "z": position.z,
                "zone": zone,
                "health": health,
            }

        async def sample_loop() -> None:
            while not stop:
                await asyncio.sleep(sample_interval)
                if not stop:
                    samples.append(observe())

        samples.append(observe())
        end = second_landmark["position"]
        sampler = asyncio.create_task(sample_loop())
        try:
            moved = await player.move_to(end["x"], end["y"], end["z"])
        finally:
            stop = True
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        samples.append(observe())

        assert moved["result"] == "arrived", moved
        assert client.position is not None
        assert math.hypot(client.position.x - end["x"], client.position.y - end["y"]) < 2.0
        assert len(samples) >= 60, f"sampled only {len(samples)} movement points"
        assert all(sample["health"] > 0 for sample in samples)
        assert (
            max(math.hypot(sample["x"] - start.x, sample["y"] - start.y) for sample in samples)
            > 1000.0
        )
        if lookup is not None:
            zones = {sample["zone"] for sample in samples if sample["zone"]}
            assert {"Elwynn Forest", "Westfall"}.issubset(zones)

        await verify_readable_chain(client, player, second_landmark)
        assert "move_failed" not in [event["kind"] for event in player.events()]

        final = player.snapshot(radius=15)
        assert final["character"]["money"] == money_before
        assert [
            (item["guid"], item["entry"], item["count"]) for item in final["inventory"]
        ] == inventory_before

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, position_x AS x, position_y AS y, position_z AS z "
            "FROM characters WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == 0
                and math.dist(
                    (rows[0]["x"], rows[0]["y"], rows[0]["z"]),
                    (end["x"], end["y"], end["z"]),
                )
                < 3.0
            ),
            before=saveall,
        )
        return {
            "character": client.character.name,
            "samples": len(samples),
            "pages": len(first_landmark["page_chain"]) + len(second_landmark["page_chain"]),
        }

    summary = world(scenario, timeout=600.0)
    assert summary["samples"] >= 60
    assert summary["pages"] == 16
