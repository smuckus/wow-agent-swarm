"""Train the early paladin abilities through the server's real trainer UI."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server

LESSONS = {
    "Devotion Aura": 465,
    "Blessing of Might": 19740,
    "Judgement": 20271,
}
LEARNED_SPELLS = set(LESSONS.values())
TRAINING_COST = 210


async def train_early_abilities(player: PlayerAPI) -> None:
    async with asyncio.timeout(10):
        while True:
            trainer = next(
                (
                    npc
                    for npc in player.snapshot()["nearby"]
                    if npc.get("name") == "Brother Sammuel" and npc.get("is_trainer")
                ),
                None,
            )
            if trainer is not None:
                break
            await asyncio.sleep(0.05)

    guid = int(trainer["guid"], 16)
    screen = await player.list_trainer("Brother Sammul")
    assert screen["result"] == "opened" and screen["greeting"], screen
    offers = {
        row["name"]: row
        for row in screen["offers"]
        if row["name"] in LESSONS and row["state"] == "available"
    }
    assert set(offers) == set(LESSONS), screen
    assert {name: row["required_level"] for name, row in offers.items()} == {
        "Devotion Aura": 1,
        "Blessing of Might": 4,
        "Judgement": 4,
    }
    assert sum(row["price"] for row in offers.values()) == TRAINING_COST
    assert player.snapshot()["character"]["money"] == TRAINING_COST
    assert LEARNED_SPELLS.isdisjoint(entry["id"] for entry in player.spellbook())

    for name in LESSONS:
        reference = "Devoton Aura" if name == "Devotion Aura" else str(offers[name]["offer"])
        trained = await player.train_spell(guid, reference)
        assert trained["result"] == "trained", trained

    async with asyncio.timeout(5):
        while not LEARNED_SPELLS.issubset(entry["id"] for entry in player.spellbook()):
            await asyncio.sleep(0.05)
    refreshed = await player.list_trainer(guid)
    assert refreshed["result"] == "opened", refreshed
    known = {offer["name"] for offer in refreshed["offers"] if offer["state"] == "known"}
    assert known >= set(LESSONS), refreshed
    repeated = await player.train_spell(guid, offers["Devotion Aura"]["offer"])
    assert repeated == {
        "result": "failed",
        "reason": "not_enough_skill",
        "trainer": trainer["guid"],
        "offer": offers["Devotion Aura"]["offer"],
    }, repeated
    aura = await player.cast("Devoton Aura")
    assert aura["result"] == "launched", aura


@pytest.fixture
def paladin_trainer_start(db, eventually):
    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        # Fund exactly the three training fees on the disposable paladin.
        with db("characters").cursor() as cursor:
            cursor.execute(
                "UPDATE characters SET level = 4, money = 210, position_x = %s, position_y = %s, "
                "position_z = %s WHERE name = %s",
                (-8916.0, -215.0, 82.3, name),
            )

    return prepare


def test_paladin_trains_early_abilities_baseline(world, paladin_trainer_start, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(class_="paladin", before_login=paladin_trainer_start)
        player = PlayerAPI(client)
        await train_early_abilities(player)
        assert player.snapshot()["character"]["money"] == 0
        assert len(player.events(("spell_trained",))) == 3
        assert {event["spell"] for event in player.events(("spell_learned",))} >= LEARNED_SPELLS
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT s.spell, c.money FROM character_spell s JOIN characters c ON c.guid=s.guid "
            "WHERE c.guid=%s AND s.active=1 AND s.disabled=0",
            client.guid,
            check=lambda rows: (
                LEARNED_SPELLS.issubset(row["spell"] for row in rows)
                and all(row["money"] == 0 for row in rows)
            ),
            before=saveall,
        )
        assert not player.events(("unparsed", "client_error"))

    world(scenario)
