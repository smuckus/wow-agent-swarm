import asyncio
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

import wowswarm.client.trainer as trainer_module
from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import UNIT_NPC_FLAG_TRAINER, F, Position, WorldObject
from wowswarm.config import ServerSettings

TRAINER = 0xF13000039D01385F
OTHER_TRAINER = 0xF13000039D013860


def trainer_client():
    client = HeadlessClient(ServerSettings(data_dir="/private/wowswarm-data"), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player")
    trainer = WorldObject(
        TRAINER,
        "creature",
        {
            F.UNIT_NPC_FLAGS: UNIT_NPC_FLAG_TRAINER,
            F.UNIT_HEALTH: 100,
            F.UNIT_MAXHEALTH: 100,
        },
        position=Position(3, 0, 0),
        name="Trainer",
    )
    client.objects.objects[TRAINER] = trainer
    client.conn = object()
    return client, trainer


def trainer_list():
    return wm.SMSG_TRAINER_LIST(
        guid=TRAINER,
        trainer_type=0,
        spells=[
            wm.TrainerSpell(
                spell=1875,
                state=wm.TrainerSpellState.GREEN,
                spell_cost=10,
                talent_point_cost=0,
                first_rank=0,
                required_level=1,
                required_skill=wm.Skill.NONE,
                required_skill_value=0,
                required_spells=[0, 0, 0],
            ),
            wm.TrainerSpell(
                spell=10321,
                state=wm.TrainerSpellState.RED,
                spell_cost=100,
                talent_point_cost=0,
                first_rank=0,
                required_level=4,
                required_skill=wm.Skill.NONE,
                required_skill_value=0,
                required_spells=[0, 0, 0],
            ),
            wm.TrainerSpell(
                spell=2018,
                state=wm.TrainerSpellState.GRAY,
                spell_cost=500,
                talent_point_cost=1,
                first_rank=1,
                required_level=5,
                required_skill=wm.Skill.BLACKSMITHING,
                required_skill_value=10,
                required_spells=[2018, 2020, 0],
            ),
        ],
        greeting="Ready for training?",
    )


def test_trainer_packets_round_trip_with_protocol_readers():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.guid_body(TRAINER))
        reader.feed_eof()
        listing = await wm.CMSG_TRAINER_LIST.read(reader, 0)
        assert listing.guid == TRAINER and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.trainer_spell(TRAINER, 1875))
        reader.feed_eof()
        purchase = await wm.CMSG_TRAINER_BUY_SPELL.read(reader, 0)
        assert (purchase.guid, purchase.id) == (TRAINER, 1875) and reader.at_eof()

    asyncio.run(scenario())


def test_list_trainer_maps_offers_and_client_visible_metadata(monkeypatch):
    async def scenario():
        client, _ = trainer_client()
        calls = []

        def describe(spell_ids, *, data_dir=None):
            calls.append((spell_ids, data_dir))
            return [
                {"id": 1875, "name": "Devotion Aura", "rank": "Rank 1"},
                {"id": 10321, "name": "Judgement", "rank": ""},
                {"id": 2018, "name": "Blacksmithing", "rank": ""},
            ]

        monkeypatch.setattr(trainer_module, "describe_spells", describe)
        sent = []
        message = trainer_list()

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            packet = SimpleNamespace(name="SMSG_TRAINER_LIST", message=message)
            assert predicate(packet)
            assert not predicate(
                SimpleNamespace(
                    name="SMSG_TRAINER_LIST",
                    message=SimpleNamespace(guid=OTHER_TRAINER),
                )
            )
            return packet

        client._request = request
        screen = await client.list_trainer(TRAINER)

        assert sent == [(packets.CMSG_TRAINER_LIST, packets.guid_body(TRAINER))]
        assert calls == [([1875, 10321, 2018], "/private/wowswarm-data")]
        assert screen == {
            "result": "opened",
            "trainer": "0xF13000039D01385F",
            "trainer_type": 0,
            "greeting": "Ready for training?",
            "offers": [
                {
                    "offer": 1875,
                    "name": "Devotion Aura",
                    "rank": "Rank 1",
                    "state": "available",
                    "price": 10,
                    "required_level": 1,
                    "required_skill": 0,
                    "required_skill_value": 0,
                    "required_spells": [],
                    "first_profession_rank": False,
                    "can_learn_profession": False,
                },
                {
                    "offer": 10321,
                    "name": "Judgement",
                    "rank": "",
                    "state": "unavailable",
                    "price": 100,
                    "required_level": 4,
                    "required_skill": 0,
                    "required_skill_value": 0,
                    "required_spells": [],
                    "first_profession_rank": False,
                    "can_learn_profession": False,
                },
                {
                    "offer": 2018,
                    "name": "Blacksmithing",
                    "rank": "",
                    "state": "known",
                    "price": 500,
                    "required_level": 5,
                    "required_skill": wm.Skill.BLACKSMITHING.value,
                    "required_skill_value": 10,
                    "required_spells": [2018, 2020],
                    "first_profession_rank": True,
                    "can_learn_profession": True,
                },
            ],
        }
        assert client._trainer_offers == (TRAINER, {1875, 10321, 2018})
        journal = client.journal.query(["trainer_offers"])[-1]
        assert journal["trainer"] == screen["trainer"]
        assert journal["offers"] == screen["offers"]

    asyncio.run(scenario())


def test_dialog_option_opens_training_from_the_server_reply(monkeypatch):
    async def scenario():
        client, _ = trainer_client()
        client.dialog = {
            "kind": "gossip",
            "guid": TRAINER,
            "options": [
                {"id": 0, "message": "I am interested in training."},
            ],
        }
        calls = []

        def describe(spell_ids, **_options):
            return [{"id": spell, "name": str(spell), "rank": ""} for spell in spell_ids]

        monkeypatch.setattr(trainer_module, "describe_spells", describe)

        async def request(opcode, body, predicate, _timeout):
            calls.append((opcode, body))
            assert not predicate(
                SimpleNamespace(
                    name="SMSG_TRAINER_LIST",
                    message=SimpleNamespace(guid=OTHER_TRAINER),
                )
            )
            reply = SimpleNamespace(name="SMSG_TRAINER_LIST", message=trainer_list())
            assert predicate(reply)
            return reply

        client._request = request
        screen = await client.select_gossip(TRAINER, 0)
        assert screen["result"] == "opened" and screen["kind"] == "trainer_list"
        assert calls == [
            (packets.CMSG_GOSSIP_SELECT_OPTION, packets.gossip_option(TRAINER, 0, None)),
        ]
        assert client.dialog is None
        assert client._trainer_offers == (TRAINER, {1875, 10321, 2018})
        assert client.journal.query(["trainer_offers"])[-1]["offers"] == screen["offers"]

    asyncio.run(scenario())


def test_list_trainer_validates_the_training_npc_and_range():
    async def scenario():
        client, trainer = trainer_client()
        requests = []

        async def request(*args):
            requests.append(args)
            raise AssertionError("no request should be sent")

        client._request = request
        missing = await client.list_trainer(999)
        assert missing == {
            "result": "failed",
            "reason": "trainer_not_visible",
            "trainer": "0x00000000000003E7",
        }

        trainer.fields[F.UNIT_NPC_FLAGS] = 4
        assert (await client.list_trainer(TRAINER))["reason"] == "trainer_not_visible"
        trainer.fields[F.UNIT_NPC_FLAGS] = UNIT_NPC_FLAG_TRAINER
        trainer.fields[F.UNIT_HEALTH] = 0
        assert (await client.list_trainer(TRAINER))["reason"] == "trainer_not_visible"
        trainer.fields[F.UNIT_HEALTH] = 100
        trainer.position = Position(6, 0, 0)
        assert (await client.list_trainer(TRAINER))["reason"] == "trainer_out_of_range"
        trainer.position = Position(3, 0, 0)
        client.conn = None
        assert (await client.list_trainer(TRAINER))["reason"] == "not_connected"
        assert requests == []

    asyncio.run(scenario())


def test_train_spell_requires_an_open_offer_and_maps_server_results(monkeypatch):
    async def scenario():
        client, _ = trainer_client()
        other = WorldObject(
            OTHER_TRAINER,
            "creature",
            {F.UNIT_NPC_FLAGS: UNIT_NPC_FLAG_TRAINER, F.UNIT_HEALTH: 100},
            position=Position(2, 0, 0),
        )
        client.objects.objects[OTHER_TRAINER] = other
        monkeypatch.setattr(
            trainer_module,
            "describe_spells",
            lambda ids, *, data_dir=None: [
                {"id": 1875, "name": "Devotion Aura", "rank": "Rank 1"},
                {"id": 10321, "name": "Judgement", "rank": ""},
                {"id": 2018, "name": "Blacksmithing", "rank": ""},
            ],
        )

        sent = []
        replies = [
            SimpleNamespace(name="SMSG_TRAINER_LIST", message=trainer_list()),
            SimpleNamespace(
                name="SMSG_TRAINER_BUY_SUCCEEDED",
                message=SimpleNamespace(guid=TRAINER, id=1875),
            ),
            SimpleNamespace(
                name="SMSG_TRAINER_BUY_FAILED",
                message=SimpleNamespace(
                    guid=TRAINER,
                    id=1875,
                    error=wm.TrainingFailureReason.NOT_ENOUGH_MONEY,
                ),
            ),
        ]

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            packet = replies.pop(0)
            assert predicate(packet)
            return packet

        client._request = request
        assert await client.train_spell(TRAINER, 1875) == {
            "result": "failed",
            "reason": "trainer_not_open",
        }

        await client.list_trainer(TRAINER)
        assert await client.train_spell(OTHER_TRAINER, 1875) == {
            "result": "failed",
            "reason": "trainer_not_open",
        }
        assert await client.train_spell(TRAINER, 999) == {
            "result": "failed",
            "reason": "spell_not_offered",
            "offer": 999,
        }

        trained = await client.train_spell(TRAINER, 1875)
        assert trained == {
            "result": "trained",
            "trainer": "0xF13000039D01385F",
            "offer": 1875,
        }
        assert client.journal.query(["spell_trained"])[-1]["offer"] == 1875

        failed = await client.train_spell(TRAINER, 1875)
        assert failed == {
            "result": "failed",
            "reason": "not_enough_money",
            "trainer": "0xF13000039D01385F",
            "offer": 1875,
        }
        assert sent == [
            (packets.CMSG_TRAINER_LIST, packets.guid_body(TRAINER)),
            (packets.CMSG_TRAINER_BUY_SPELL, packets.trainer_spell(TRAINER, 1875)),
            (packets.CMSG_TRAINER_BUY_SPELL, packets.trainer_spell(TRAINER, 1875)),
        ]

    asyncio.run(scenario())


def test_trainer_timeout_clears_the_open_list():
    async def scenario():
        client, _ = trainer_client()
        listings = [SimpleNamespace(name="SMSG_TRAINER_LIST", message=trainer_list())]

        async def first_request(opcode, body, predicate, timeout):
            return listings.pop(0)

        client._request = first_request
        await client.list_trainer(TRAINER)
        assert client._trainer_offers is not None

        async def timeout(*args):
            raise TimeoutError

        client._request = timeout
        assert await client.list_trainer(TRAINER) == {
            "result": "failed",
            "reason": "timeout",
            "trainer": "0xF13000039D01385F",
        }
        assert client._trainer_offers is None
        assert (await client.train_spell(TRAINER, 1875))["reason"] == "trainer_not_open"

    asyncio.run(scenario())
