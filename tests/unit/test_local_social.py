"""Both players use independent language calls. Only the server transports their words."""

import asyncio
import json
import struct
from copy import deepcopy
from types import SimpleNamespace

import pytest

from wowswarm.client import packets
from wowswarm.client.events import ObservationEvent
from wowswarm.client.journal import Journal
from wowswarm.evaluation.local_social import ItemAdvice, Lead
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.inference.backend import ModelReply
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry
from wowswarm.runtime.skill_effects import STARTER_EFFECTS

QUESTION = "Where can I get a Pearl around here?"
REPLY = "I got my Pearl from a Tide Crab."
PEER = dict(type="player", guid="0xB", name="Mira", alive=True, distance=5)


class Player(PlayerAPI):
    def __init__(self):
        super().__init__(SimpleNamespace(journal=Journal()))
        self.sent = []
        self.state = dict(
            character=dict(map_id=1, alive=True, level=4, guid="0xA"),
            quest_log={1: {}},
            quests={
                1: dict(
                    objective_text="Gather two pearls.",
                    objectives=[dict(item_name="Pearl", required_item_id=3, required_item_count=2)],
                )
            },
            nearby=[PEER.copy()],
        )

    def snapshot(self):
        return self.state

    async def say(self, msg):
        self.sent.append(("say", msg))

    async def whisper(self, name, msg):
        self.sent.append((name, msg))

    def receive(self, message, channel="say", sender="0xB"):
        with self._client.journal.packet("SMSG_MESSAGECHAT"):
            return ObservationEvent.from_entry(
                self._client.journal.record(
                    "chat", chat_type=channel, sender_guid=sender, message=message
                )
            )


class Writer:
    def __init__(self, *responses):
        self.requests = []
        self.responses = iter(responses)

    async def complete(self, messages):
        self.requests.append(json.loads(messages[1]["content"]))
        await asyncio.sleep(0)
        message, source = next(self.responses)
        return ModelReply(json.dumps(dict(message=message, item="Pearl", source=source)))


def create(tmp_path, *responses):
    return ItemAdvice(
        Player(),
        lambda *a, **kw: None,
        tmp_path / "sources.json",
        "test",
        backend=Writer(*responses),
    )


def test_chat_packet_and_private_events():
    assert packets.whisper("Mira", "Hi", 7) == struct.pack("<II", 6, 7) + b"Mira\x00Hi\x00"
    for target, text in [("Mira", "Hi\x00there"), ("Mira", "é" * 128), ("Mira\x00", "Hi")]:
        with pytest.raises(ValueError):
            packets.whisper(target, text, 7)
    player = Player()
    player.receive(REPLY, "whisper")
    player._client.journal.record("said", chat_type="whisper", recipient="Mira", message=QUESTION)
    assert [e["message"] for e in player.events()] == [REPLY, QUESTION]
    assert not AgentTelemetry().attach(player._client).journal()


@pytest.mark.parametrize("change", ["player_left", "complete", "combat", "got_item"])
def test_no_stale_questions(tmp_path, change):
    async def run():
        agent = create(tmp_path, (QUESTION, ""))
        state = agent.player.state
        agent.ask(state)
        agent.ask(state)
        if change == "player_left":
            state["nearby"][0]["guid"] = "0xC"
        elif change == "complete":
            state["quest_log"][1]["complete"] = True
        elif change == "combat":
            state["character"]["in_combat"] = True
        else:
            state["quests"][1]["objectives"][0]["inventory_count"] = 2
        await agent.job
        assert not agent.player.sent and not agent.pending and len(agent.backend.requests) == 1

    asyncio.run(run())


def test_listener_reads_the_question_and_only_replies_from_own_evidence(tmp_path):
    async def run():
        agent = create(tmp_path, (REPLY, "Tide Crab"))
        p = agent.player
        await agent.hear(p.receive(QUESTION))
        assert agent.job is None
        agent.record(1, 3, "Pearl", "Tide Crab", {"sequence": 8})
        await agent.hear(p.receive(QUESTION, "whisper", "0xC"))
        assert agent.job is None
        async with agent.watch():
            p.receive(QUESTION)
            async with asyncio.timeout(1):
                while not agent.job:
                    await asyncio.sleep(0)
            await agent.job
            await agent.hear(p.receive(QUESTION))
        assert p.sent == [("Mira", REPLY)]
        assert agent.backend.requests == [
            dict(
                question=QUESTION,
                personal_sightings=[],
                personal_loot=[dict(item="Pearl", source="Tide Crab")],
            )
        ]
        assert create(tmp_path).verified == agent.verified
        p.state["character"]["guid"] = "0xD"
        assert not ItemAdvice(p, agent.audit, agent.path, "test").verified

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply,source",
    [
        ("Try the Pearl from a Bat.", "Bat"),
        ("I found a Pearl.", "Tide Crab"),
        ("/invite Tide Crab Pearl", "Tide Crab"),
        (REPLY + "\nspam", "Tide Crab"),
    ],
)
def test_bad_generated_answers_are_not_sent(tmp_path, reply, source):
    async def run():
        agent = create(tmp_path, (reply, source))
        agent.record(1, 3, "Pearl", "Tide Crab", {"sequence": 8})
        await agent.hear(agent.player.receive(QUESTION))
        await agent.job
        assert not agent.player.sent

    asyncio.run(run())


def test_whisper_can_change_a_plan_but_only_own_loot_proves_the_claim(tmp_path):
    async def run():
        agent = create(tmp_path, (QUESTION, ""), ("", "Tide Crab"))
        planner = LocalQuestPlanner(sustained=True)
        adventure = planner.adventure
        adventure.advice = agent
        p = agent.player
        state = p.state
        agent.ask(state)
        await agent.job
        assert p.sent == [("say", QUESTION)]
        state["nearby"].clear()
        await agent.hear(p.receive(REPLY, "whisper", "0xC"))
        assert len(agent.backend.requests) == 1
        await agent.hear(p.receive(REPLY, "whisper"))
        await agent.job
        assert not adventure.sources and not agent.verified
        assert agent.backend.requests[-1] == dict(question=QUESTION, reply=REPLY, item="Pearl")
        crab = dict(name="Tide Crab", level=4, alive=True, type="creature", guid="0xF", distance=6)
        state["nearby"] = [dict(crab, name="Mouse", guid="0xE", distance=1), crab]

        def choose(policy):
            return policy.choose(
                state,
                [],
                {"approach_known_target": ("target", []), "talk": ("target", [])},
                lambda name: STARTER_EFFECTS.get(name, ()),
            )[0]

        assert choose(LocalQuestPlanner(sustained=True)).inputs["target"] == "0xE"
        assert choose(planner).inputs["target"] == "0xF"
        crab.update(alive=False, lootable=True)
        after = deepcopy(state)
        after["quests"][1]["objectives"][0]["inventory_count"] = 1
        proof = dict(
            sequence=5,
            event_source="SMSG_LOOT_RESPONSE",
            guid=15,
            loot_source={"name": "Tide Crab"},
            items=[dict(item=3)],
        )

        def loot(last, receipt):
            adventure.observe_result(
                "loot", {"target": "0xF"}, state, last, "done", "stored", loot_events=[receipt]
            )

        loot(state, proof)
        for change in [dict(guid=14), dict(items=[]), dict(event_source="client")]:
            loot(after, proof | change)
        assert not adventure.sources and not agent.verified
        loot(after, proof)
        assert adventure.sources == {3: "Tide Crab"} and agent.verified[3]["source"] == "Tide Crab"
        assert not agent.leads

    asyncio.run(run())


def test_misdirected_tip_never_unlocks_friendly_combat(tmp_path):
    agent = create(tmp_path)
    state = agent.player.state
    state["nearby"] = [
        dict(
            type="creature",
            name="Guard",
            alive=True,
            level=4,
            static_faction_reaction="friendly",
            guid="0xF",
            distance=1,
        )
    ]
    agent.leads[(1, 3)] = Lead("Guard", "Mira", float("inf"))
    planner = LocalQuestPlanner(sustained=True)
    planner.adventure.advice = agent
    _, plans = planner.choose(
        state,
        [],
        {"approach_known_target": ("target", []), "talk": ("target", [])},
        lambda name: STARTER_EFFECTS.get(name, ()),
    )
    assert all(s["action"] != "fight" for plan in plans for s in plan["steps"])


def test_no_question_for_supplied_tools_or_already_known_sources(tmp_path):
    agent = create(tmp_path)
    state = agent.player.state
    state["quests"][1]["source_item_id"] = 3
    agent.ask(state)
    del state["quests"][1]["source_item_id"]
    agent.record(1, 3, "Pearl", "Tide Crab", {"sequence": 8})
    agent.ask(state)
    assert agent.job is None and not agent.backend.requests


def test_unverified_reply_cannot_be_relayed_or_survive_expiry(tmp_path):
    async def run():
        agent = create(tmp_path, (QUESTION, ""), ("", "Tide Crab"))
        p = agent.player
        agent.ask(p.state)
        await agent.job
        await agent.hear(p.receive(REPLY, "whisper"))
        await agent.job
        assert agent.leads and not agent.verified
        await agent.hear(p.receive(QUESTION))
        assert len(agent.backend.requests) == 2
        agent.leads[(1, 3)].until = 0
        agent.ask(p.state)
        assert not agent.leads and not agent.path.exists()

    asyncio.run(run())


def test_listener_shutdown_cancels_inference(tmp_path):
    async def run():
        agent = create(tmp_path)
        entered = asyncio.Event()

        async def slow(messages):
            entered.set()
            await asyncio.Event().wait()

        agent.backend.complete = slow
        async with agent.watch():
            agent.ask(agent.player.state)
            await asyncio.wait_for(entered.wait(), timeout=1)
        assert agent.job.cancelled() and not agent.player.sent

    asyncio.run(run())


def test_prior_meeting_and_delayed_inbox_survive_restarts(tmp_path):
    from wowswarm.runtime.memory import AgentMemory

    async def run():
        p = Player()
        memory = AgentMemory(tmp_path / "memory.sqlite", "0xA", tmp_path / "episodes")
        memory.observe_snapshot(p.snapshot())
        p.state["nearby"].clear()
        path = tmp_path / "own.json"

        def boot(*responses):
            return ItemAdvice(
                p, lambda *a, **kw: None, path, "test", memory=memory, backend=Writer(*responses)
            )

        first = boot((QUESTION, ""))
        first.ask(p.state)
        await first.job
        assert p.sent == [("Mira", QUESTION)]
        second = boot()
        second.pending[3]["sent"] -= 300
        second.next_question = 0
        second.ask(p.state)
        assert not second.job
        async with second.watch():
            await second.hear(p.receive(REPLY, "whisper"))
            assert second.queue[0]["phase"] == "interpret"
        third = boot(("", "Tide Crab"))
        async with third.watch():
            await third.job
            assert third.leads[(1, 3)].speaker == "Mira"
            assert not third.pending and not third.verified
        assert boot().leads[(1, 3)].source == "Tide Crab"

    asyncio.run(run())


def test_answer_inbox_keeps_unrelated_questions_while_gpu_occupied(tmp_path):
    from wowswarm.inference.admission import InferenceAdmission

    async def run():
        agent = create(tmp_path, (REPLY, "Tide Crab"), (REPLY, "Tide Crab"))
        agent.record(1, 3, "Pearl", "Tide Crab", {"sequence": 8})
        gate = InferenceAdmission(slots=1)
        agent.admission = gate
        p = agent.player
        p.state["nearby"].append(dict(PEER, guid="0xC", name="Ana"))
        async with gate.lease("other", planner=True):
            await agent.hear(p.receive(QUESTION))
            await asyncio.sleep(0)
            await agent.hear(p.receive(QUESTION))
            await agent.hear(p.receive(QUESTION, sender="0xC"))
            assert len(agent.queue) == 2 and not p.sent
            assert gate.snapshot()["background_queued"] == 1
        await agent.job
        assert p.sent == [("Mira", REPLY), ("Ana", REPLY)]

    asyncio.run(run())


def test_reply_after_completion_is_saved_without_making_work_or_spreading_it(tmp_path):
    async def run():
        agent = create(tmp_path, (QUESTION, ""), ("", "Tide Crab"))
        p = agent.player
        agent.ask(p.state)
        await agent.job
        p.state["quest_log"][1]["complete"] = True
        agent.ask(p.state)
        await agent.hear(p.receive(REPLY, "whisper"))
        await agent.job
        assert agent.exchange["phase"] == "Late reply · saved"
        assert not agent.verified
        assert create(tmp_path).leads[(1, 3)].source == "Tide Crab"
        await agent.hear(p.receive(QUESTION))
        assert len(agent.backend.requests) == 2

    asyncio.run(run())


def test_prior_success_and_offline_reply_change_recipient(tmp_path):
    async def run():
        agent = create(tmp_path, (QUESTION, ""), (QUESTION, ""))
        agent._remember("0xB", "Mira", 1)
        agent._remember("0xC", "Ana", 2)
        agent.contacts["0xB"]["helped"] = 1
        state = agent.player.state
        state["nearby"].clear()
        agent.ask(state)
        await agent.job
        assert agent.player.sent == [("Mira", QUESTION)]
        with agent.player._client.journal.packet("SMSG_CHAT_PLAYER_NOT_FOUND"):
            entry = agent.player._client.journal.record("whisper_unavailable", recipient="Mira")
        await agent.hear(ObservationEvent.from_entry(entry))
        assert not agent.pending
        agent.next_question = 0
        agent.ask(state)
        await agent.job
        assert agent.player.sent[-1] == ("Ana", QUESTION)

    asyncio.run(run())


def test_search_lead_remains_a_candidate_after_six_probes(tmp_path):
    import time

    agent = create(tmp_path)
    state = agent.player.state
    planner = LocalQuestPlanner(sustained=True)
    planner.adventure.advice = agent
    tip = Lead("Tide Crab", "Mira", time.time() + 300)
    agent.leads[(1, 3)] = tip

    def choose():
        return planner.choose(
            state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda name: STARTER_EFFECTS.get(name, ()),
        )[0]

    move = choose()
    assert move.skill == "explore_for"
    planner.adventure.observe_result(move.skill, move.inputs, state, state, "interrupted", "combat")
    assert tip.probes == 0
    for i in range(6):
        state["character"]["position"] = {"x": 20 * (i + 1)}
        move = choose()
        assert move.skill == "explore_for"
        planner.adventure.observe_result(move.skill, move.inputs, state, state, "done", "unseen")
    assert create(tmp_path).leads[(1, 3)].probes == 6
    assert choose().skill == "explore_for"
    assert not agent.verified
    state["nearby"] = [
        dict(name="Mouse", level=4, alive=True, type="creature", guid="0xE", distance=1),
        dict(name="Tide Crab", level=4, alive=True, type="creature", guid="0xF", distance=15),
    ]
    move = choose()
    assert move.skill == "fight" and move.inputs["target"] == "0xF"
    assert not agent.verified


def test_every_objective_can_ask_for_directions_independently():
    from wowswarm.evaluation.quest_directions import objectives

    state = Player().state
    info = state["quests"][1]
    info.update(title="Coast patrol", objective_text="Bring the report to Captain Mira.")
    info["objectives"].extend(
        [
            dict(creature_id=7, kill_count=2, target_name="Cave Bat"),
            dict(gameobject_id=4, gameobject_count=1, target_name="Hidden Lever"),
            dict(creature_id=8, kill_count=1, server_count=1, target_name="Finished"),
        ]
    )

    def steps():
        return [
            (d["step"], d["target"]) for _, d in objectives(state, {3: dict(source="Tide Crab")})
        ]

    assert steps() == [("item", "Tide Crab"), ("kill", "Cave Bat"), ("interact", "Hidden Lever")]
    info["objectives"][1]["server_count"] = 2
    assert steps() == [("item", "Tide Crab"), ("interact", "Hidden Lever")]
    state["quest_log"][1]["complete"] = True
    assert steps() == [("turn-in", None)]
    assert next(objectives(state, {}))[1]["objective"] == info["objective_text"]
    state["quest_log"][1].clear()
    info.update(objective_text="Use the lens near the ruins.", objectives=[])
    assert steps() == [("objective", None)]
    assert next(objectives(state, {}))[1]["objective"] == info["objective_text"]
    state["quest_log"][1]["failed"] = True
    assert not steps()


def test_location_tip_stays_private_and_tentative_across_restarts(tmp_path):
    from wowswarm.runtime.memory import AgentMemory

    async def run():
        p = Player()
        state = p.state
        state["quests"][1] = dict(
            title="Hidden entrance", objective_text="Use the lens near the ruins."
        )
        memory = AgentMemory(tmp_path / "mem.sqlite", "0xA", tmp_path / "episodes")
        memory.observe_snapshot(state)
        state["nearby"].clear()
        question = "Do you know where the ruins are? Thanks!"
        answer = "I saw the Stone Arch on map 1 (-55.25, 210, 13)."
        path = tmp_path / "sources.json"

        def boot():
            return ItemAdvice(
                p,
                lambda *a, **kw: None,
                path,
                "test",
                backend=Writer((question, "")),
                memory=memory,
            )

        agent = boot()
        agent.ask(state)
        await agent.job
        assert p.sent == [("Mira", question)]
        agent = boot()

        async def interpret(messages):
            assert json.loads(messages[-1]["content"])["reply"] == answer
            return ModelReply(json.dumps(dict(target="Stone Arch", map=1, x=-55.25, y=210, z=13)))

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(p.receive(answer, "whisper", "0xC"))
        assert not agent.job
        await agent.hear(p.receive(answer, "whisper"))
        await agent.job
        agent = boot()
        assert not agent.search_region((0, 1, "stone arch"))
        assert not agent.search_region((1, 2, "stone arch"))
        assert not agent.search_region((1, 1, "other"))
        region = agent.search_region((1, 1, "stone arch"))
        assert region.center == (-55.25, 210) and region.height == 13
        assert not memory.search("world", "Stone Arch")[0]
        assert not agent.contacts["0xB"]["helped"]
        planner = LocalQuestPlanner(sustained=True)
        planner.adventure.advice = agent
        selected = planner.choose(
            state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda name: STARTER_EFFECTS.get(name, ()),
        )[0]
        assert selected.skill == "explore_for" and selected.inputs == dict(
            target="Stone Arch", quest=1
        )
        state["nearby"] = [
            dict(type="gameobject", name="Stone Arch", position=dict(x=-55, y=210, z=14))
        ]
        agent.ask(state)
        assert not agent.directions and boot().contacts["0xB"]["helped"] == 1
        assert not agent.verified

    asyncio.run(run())


def test_coordinates_must_come_from_the_chat():
    from wowswarm.evaluation.quest_directions import parse_point

    row = dict(target="Archive", map=0, x=-12, y=91, z=3)
    assert parse_point(row, "Archive, map 0 (-12, 91, 3).")["point"] == [-12, 91, 3]
    assert not parse_point(row, "Archive, map 0 (12, 91, 3).")
    assert not parse_point(row, "Archive at 12, 91")
    assert not parse_point(row, "Other, map 0 (-12, 91, 3).")
    assert not parse_point(dict(row, z=float("nan")), "Archive, map 0 (-12, 91, nan).")


def test_directions_are_written_by_the_helper_and_verified_only_at_destination(tmp_path):
    from wowswarm.runtime.memory import AgentMemory

    async def run():
        p = Player()
        state = p.state
        state["quests"][1] = dict(
            title="Coastal watch",
            objective_text="Hunt the Tide Crab.",
            objectives=[dict(creature_id=8, target_name="Tide Crab", kill_count=1)],
        )
        memory = AgentMemory(tmp_path / "memory.sqlite", "0xA", tmp_path / "episodes")
        state["nearby"].append(
            dict(type="creature", name="Tide Crab", guid="0xD", position=dict(x=12, y=20, z=4))
        )
        memory.observe_snapshot(state)
        state["nearby"].pop()
        # The model transposes digits. The actual whisper must preserve that error.
        answer = "I saw a Tide Crab in Coast on map 1 (120, 20, 4)."
        question = "Where is the Tide Crab? Thanks!"
        writer = Writer((answer, ""))
        helper = ItemAdvice(
            p,
            lambda *a, **kw: None,
            tmp_path / "helper.json",
            "test",
            backend=writer,
            memory=memory,
        )
        await helper.hear(p.receive(question))
        await helper.job
        assert p.sent == [("Mira", answer)]
        assert writer.requests[0]["personal_sightings"][0]["x"] == 12
        agent = create(tmp_path, (question, ""))
        agent.player.state = state
        agent.ask(state)
        await agent.job

        async def interpret(messages):
            return ModelReply(json.dumps(dict(target="Coast", map=1, x=120, y=20, z=4)))

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(agent.player.receive(answer, "whisper"))
        await agent.job
        assert agent.search_region((1, 1, "tide crab")).center == (120, 20)
        state["character"].update(location=dict(zone="Coast"), position=dict(x=120, y=20, z=4))
        agent.ask(state)
        assert not agent.directions and not agent.contacts["0xB"]["helped"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        dict(skill="search_nearby", args=dict(target="Bell", item="W")),
        dict(skill="move_by_bearing", args=dict(heading="S", yards=999)),
        dict(skill="follow_road_segment", args=dict(heading="X", yards=40)),
        dict(skill="fight", args=dict(target="Somebody else")),
        dict(skill="whisper", args=dict(target="Bell")),
        dict(skill="use", args=dict(item="Bell", extra=123)),
    ],
)
def test_malformed_advice_cannot_skip_to_a_dependent_step(invalid):
    from wowswarm.evaluation.social_actions import parse

    second = dict(skill="talk", args={"target": "Bell"})
    assert not parse([invalid, second], "Where is Bell?", "Bell is west.")
    assert not parse([second] * 4, "Where is Bell?", "Bell is west.")


def test_advice_requires_unique_current_local_operator():
    from wowswarm.evaluation.social_actions import ground
    from wowswarm.runtime.task_planner import Operator

    state = Player().state
    step = dict(skill="fight", args={"target": "Crab"})
    assert not ground(step, state, {}, [], 1)
    ops = []
    for guid in ("0x01", "0x02"):
        state["nearby"].append(dict(type="creature", guid=guid, name="Crab"))
        ops.append(Operator("fight", {"target": guid}, frozenset(), frozenset()))
    assert not ground(step, state, {}, ops, 1)
    assert ground(step, state, {}, ops[:1], 1) == ("fight", {"target": "0x01"})
    road = dict(skill="follow_road_segment", args={"heading": "S", "yards": 50})
    assert not ground(road, state, {}, ops, 1)
    assert ground(road, state, {"follow_road_segment": ("heading", ["S"])}, ops, 1)
    state["character"]["in_combat"] = True
    assert not ground(road, state, {"follow_road_segment": ("heading", ["S"])}, ops, 1)


def test_chat_plan_competes_then_regrounds_between_observed_steps(tmp_path):
    async def run():
        state = Player().state
        state["quests"][1] = dict(title="Market", objective_text="Speak with Bell.")
        agent = create(tmp_path, ("Where is Bell?", ""))
        agent.player.state = state
        agent.ask(state)
        await agent.job
        steps = [
            dict(skill="move_by_bearing", args=dict(heading="S", yards=45)),
            dict(skill="follow_road_segment", args=dict(heading="E", yards=40)),
        ]

        async def interpret(messages):
            return ModelReply(json.dumps(dict(target="Bell", point=None, actions=steps)))

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(
            agent.player.receive("Head south then follow the road east to Bell.", "whisper")
        )
        await agent.job
        planner = LocalQuestPlanner(sustained=True)

        def choose(road=False):
            planner.adventure.advice = agent
            return planner.choose(
                state,
                [],
                {
                    "approach_known_target": ("target", []),
                    "talk": ("target", []),
                    "follow_road_segment": ("heading", ["E"] if road else []),
                },
                lambda k: STARTER_EFFECTS.get(k, ()),
            )[0]

        assert choose().inputs == steps[0]["args"]
        agent.result(
            "move_by_bearing", steps[0]["args"], "done", [dict(kind="moved", status="verified")]
        )
        agent = create(tmp_path)
        agent.player.state = state
        assert choose().skill != "follow_road_segment"
        assert choose(True).skill == "follow_road_segment"
        state["nearby"].append(
            dict(type="creature", guid="0xF", name="Bell", alive=True, distance=6)
        )
        agent.ask(state)
        assert not agent.directions
        assert choose(True).skill != "follow_road_segment"
        state["quest_log"].clear()
        agent.ask(state)
        assert not agent.plans

    asyncio.run(run())


def test_item_reply_uses_same_planner_and_never_claims_a_kill_on_damage(tmp_path):
    async def run():
        agent = create(tmp_path, (QUESTION, ""))
        p = agent.player
        p.state["quests"][1]["title"] = "Find pearls"
        agent.ask(p.state)
        await agent.job
        steps = [dict(skill=skill, args=dict(target="Tide Crab")) for skill in ("fight", "loot")]

        async def interpret(messages):
            return ModelReply(
                json.dumps(dict(item="Pearl", source="Tide Crab", message="", actions=steps))
            )

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(p.receive(REPLY, "whisper"))
        await agent.job
        agent = ItemAdvice(p, lambda *a, **kw: None, agent.path, "test", backend=Writer())
        assert next(agent.suggestions(p.state))[2] == steps[0]
        p.state["nearby"] = [
            dict(name="Tide Crab", level=4, type="creature", guid="0xF", alive=True, distance=6)
        ]
        planner = LocalQuestPlanner(sustained=True)
        planner.adventure.advice = agent
        chosen = planner.choose(
            p.state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda k: STARTER_EFFECTS.get(k, ()),
        )[0]
        assert agent.chosen and chosen.skill == "fight" and chosen.inputs == dict(target="0xF")
        agent.result("fight", chosen.inputs, "done", [dict(kind="damaged", status="verified")])
        assert not agent.plans and not agent.verified and not agent.contacts["0xB"]["helped"]

    asyncio.run(run())


def test_planner_can_decline_or_abandon_a_suggestion(tmp_path):
    import time

    agent = create(tmp_path)
    p = agent.player
    p.state["quests"][1].update(
        title="Coastal watch",
        objective_text="Hunt the Tide Crab.",
        objectives=[dict(creature_id=42, target_name="Tide Crab", kill_count=1)],
    )
    proposal = dict(skill="move_by_bearing", args=dict(heading="W", yards=55))
    agent._plan("where/1/kill/42", dict(quest=1, sequence=42), [proposal], "Tide Crab", 1)
    planner = LocalQuestPlanner(sustained=True)
    planner.adventure.advice = agent

    def choose():
        return planner.choose(
            p.state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda k: STARTER_EFFECTS.get(k, ()),
        )[0]

    p.state["nearby"] = [
        dict(
            name="Tide Crab", type="creature", entry=42, level=4, guid="0xF", distance=4, alive=True
        )
    ]
    assert choose().skill == "fight" and not agent.chosen
    p.state["nearby"] = []
    p.state["quest_log"][1]["failed"] = True
    agent.next_question = time.time() + 60
    agent.ask(p.state)
    assert not agent.plans and choose().inputs != proposal["args"]


def test_social_budget_persists_and_never_holds_gpu_while_throttled(tmp_path):
    import time

    from wowswarm.evaluation.local_social import CALL_LIMIT, CALL_WINDOW
    from wowswarm.inference.admission import InferenceAdmission

    async def run():
        agent = create(tmp_path)
        agent.calls = [time.time()] * CALL_LIMIT
        agent._save()
        restored = create(tmp_path, (QUESTION, ""))
        gate = restored.admission = InferenceAdmission(slots=1)
        limited = asyncio.Event()

        def audit(kind, **fields):
            if kind == "social_rate_limited":
                limited.set()

        restored.audit = audit
        async with restored.watch():
            restored.ask(restored.player.state)
            await asyncio.wait_for(limited.wait(), 1)
            assert not restored.player.sent
            assert not any(gate.snapshot().values())
            async with gate.lease("another", planner=False, lane="consultation"):
                assert gate.snapshot()["background_active"] == 1
        # A deferred job remains in the mailbox and consumes one call when admitted.
        retry = create(tmp_path, (QUESTION, ""))
        retry.calls = [time.time() - CALL_WINDOW - 1] * CALL_LIMIT
        async with retry.watch():
            await retry.job
            assert len(retry.calls) == 1 and retry.player.sent
            assert retry.next_question >= time.time() + 110

    asyncio.run(run())


def test_unusable_directions_allow_another_peer_and_a_late_correction(tmp_path):
    async def run():
        question = "Where is the hidden entrance?"
        agent = create(tmp_path, (question, ""))
        state = agent.player.state
        state["quests"][1] = dict(title="Hidden entrance", objective_text="Find the ruins.")
        state["nearby"].clear()
        agent._remember("0xB", "Mira", 5)
        agent._remember("0xC", "Ana", 4)
        agent.ask(state)
        await agent.job
        assert agent.player.sent == [("Mira", question)]

        async def read(messages):
            reply = json.loads(messages[-1]["content"])["reply"]
            if "arch" in reply:
                return ModelReply(json.dumps(dict(target="arch", map=1, x=12, y=15, z=8)))
            return ModelReply(json.dumps(dict(actions=[])))

        agent.interpreter = SimpleNamespace(complete=read)
        await agent.hear(agent.player.receive("I have no idea.", "whisper"))
        await agent.job
        assert not agent.directions
        agent = create(tmp_path, (question, ""))
        agent.player.state = state
        agent.ask(state)
        assert not agent.player.sent and not agent.job
        agent.next_question = 0
        agent.ask(state)
        await agent.job
        assert agent.player.sent == [("Ana", question)]
        agent.interpreter = SimpleNamespace(complete=read)
        await agent.hear(agent.player.receive("I found the arch at map 1 (12, 15, 8).", "whisper"))
        await agent.job
        assert next(iter(agent.directions.values()))["peer"] == "Mira"
        assert list(agent.pending.values())[0]["audience"] == {"0xC": "Ana"}

    asyncio.run(run())


def stalled(state, reason="action_cycle"):
    from wowswarm.runtime.blockers import BlockerLedger

    state.update(quest_log={}, quests={})
    ledger = BlockerLedger(state["character"]["guid"], "Explore")
    for t in (180, 181):
        ledger.observe(
            dict(
                t=t,
                seconds_without_progress=t,
                xp=0,
                level=4,
                quests=[],
                blockers=[dict(reason="no_xp_or_quest_progress"), dict(reason=reason)],
            )
        )
        ledger.step(
            dict(
                action="move_by_bearing",
                args=dict(heading="S"),
                status="needs_replan",
                result="blocked",
            )
        )
    return ledger


def test_help_changes_nonquest_choice_after_restart_and_checks_effects(tmp_path):
    async def run():
        q = "I keep running south into a wall. Any tips?"
        a = "I made it around by heading east for 25 yards."
        agent = create(tmp_path, (q, ""))
        state = agent.player.state
        ledger = agent.ledger = stalled(state)
        ledger.acknowledge(ledger.state["episode"])
        agent.ask(state)
        await agent.job
        assert agent.player.sent == [("Mira", q)]
        agent.ask(state)
        assert len(agent.backend.requests) == 1
        agent = create(tmp_path)
        agent.ledger = ledger
        agent.player.state = state
        events = []
        agent.audit = lambda kind, **kw: events.append((kind, kw))

        async def interpret(messages):
            assert json.loads(messages[-1]["content"])["reply"] == a
            return ModelReply(
                json.dumps(
                    dict(
                        option=0,
                        actions=[dict(skill="move_by_bearing", args=dict(heading="E", yards=25))],
                    )
                )
            )

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(agent.player.receive(a, "whisper", "0xC"))
        assert not agent.job
        await agent.hear(agent.player.receive(a, "whisper"))
        await agent.job
        planner = LocalQuestPlanner(sustained=True)
        planner.adventure.advice = agent
        choice = planner.choose(
            state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda name: STARTER_EFFECTS.get(name, ()),
        )[0]
        assert choice.inputs == dict(heading="E", yards=25)
        selected = dict(events)["advice_selected"]
        assert selected["without_proposal"]["args"] != choice.inputs
        assert selected["scope"]["quest"] is None
        agent.result(choice.skill, choice.inputs, "done", [dict(kind="moved", status="verified")])
        assert not agent.plans and dict(events)["advice_result"]["verified"] == ["moved"]

    asyncio.run(run())


def test_help_requires_own_evidence_and_excludes_chat_and_failed_attempts(tmp_path):
    async def run():
        agent = create(tmp_path)
        agent.ledger = stalled(agent.player.state)
        q = "I have no bag space. Any tips?"
        step = dict(
            t=1,
            kind="step",
            action="sell",
            args=dict(target="Mina"),
            result="sold",
            status="done",
            effects=[dict(kind="sold", status="verified")],
        )
        (tmp_path / "decisions.jsonl").write_text(
            "\n".join(
                map(
                    json.dumps,
                    [
                        step,
                        dict(step, kind="blocker_answer", result="other chat"),
                        dict(step, status="needs_replan", result="failed"),
                    ],
                )
            )
        )

        async def answer(messages):
            evidence = json.loads(messages[-1]["content"])["evidence"]
            assert len(evidence) == 1 and evidence["1"]["result"] == "sold"
            return ModelReply(
                json.dumps(dict(intent="other", evidence=1, message="I sold my junk to Mina."))
            )

        agent.helper = SimpleNamespace(complete=answer)
        await agent.hear(agent.player.receive(q, "whisper"))
        await agent.job
        assert agent.player.sent == [("Mira", "I sold my junk to Mina.")]

    asyncio.run(run())


def test_help_cannot_action_a_resolved_problem_or_a_disappeared_option(tmp_path):
    from wowswarm.evaluation import peer_help, social_actions

    p = Player()
    book = stalled(p.state, "full_bags")
    scope, ctx = peer_help.request(book, p.state)
    assert ctx["focus"]["reason"] == "full_bags"
    assert peer_help.active(scope, book, p.state)
    assert not peer_help.active(scope, book, p.state, dict(blockers=[], quests=[]))
    book.observe(dict(t=182, seconds_without_progress=0, level=4, xp=20, quests=[], blockers=[]))
    assert not peer_help.active(scope, book, p.state)
    assert not social_actions.ground(dict(skill="rest", args={}, local=True), p.state, {}, [], None)


def test_kill_is_not_a_verified_drop_or_a_sighting_with_coordinates():
    kill = dict(action="fight", result="defeated Boar", verified=["defeated"])
    assert not ItemAdvice._supports_answer("item_source", kill, "Get the meat from Boar.")
    assert not ItemAdvice._supports_answer("directions", kill, "Boar at map 1 (12, 10, 0).")
    point = dict(name="Boar", map=1, x=12, y=10, z=0)
    assert not ItemAdvice._supports_answer("directions", point, "Boar at map 1 (11, 10, 0).")
    assert ItemAdvice._supports_answer("directions", point, "Boar at map 1 (12, 10, 0).")


def test_peer_menu_excludes_ambiguous_instances_and_rechecks_legal_exit(tmp_path):
    from wowswarm.evaluation import peer_help
    from wowswarm.runtime.task_planner import Operator

    agent = create(tmp_path)
    state = agent.player.state
    state["nearby"] = [dict(name="Rat", guid=g) for g in ("0x1", "0x2")]
    ops = [
        Operator("fight", dict(target=u["guid"]), frozenset(), frozenset()) for u in state["nearby"]
    ]
    assert not peer_help.options(ops, state)
    state["nearby"] = []
    state["character"]["position"] = dict(x=1, y=2, z=3)
    agent.ledger = stalled(state)
    planner = LocalQuestPlanner(sustained=True)
    planner.adventure.advice = agent

    def choose():
        return planner.choose(
            state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda name: STARTER_EFFECTS.get(name, ()),
        )[0]

    assert choose().skill == "move_by_bearing"
    assert any(o["skill"] == "walk_out_of_obstacle" for o in agent.options)
    scope, _ = peer_help.request(agent.ledger, state)
    agent.plans["test"] = dict(
        map_id=1,
        until=1e12,
        quest=None,
        help=scope,
        sequence=2,
        peer="Mira",
        cursor=0,
        actions=[dict(skill="walk_out_of_obstacle", args={}, local=True)],
    )
    state["transport"] = {"name": "Boat"}
    assert choose().skill != "walk_out_of_obstacle"
    del state["transport"]
    assert choose().skill == "walk_out_of_obstacle"


def test_reply_binds_to_original_option_even_if_menu_changes_while_queued(tmp_path):
    from wowswarm.evaluation import peer_help
    from wowswarm.runtime.task_planner import Operator

    async def run():
        agent = create(tmp_path, ("I am stuck. How did you get clear?", ""))
        state = agent.player.state
        agent.ledger = stalled(state)
        agent.ask(state)
        await agent.job
        exits = [
            Operator(name, {}, frozenset(), frozenset())
            for name in ("rest", "walk_out_of_obstacle")
        ]
        agent.options = peer_help.options(exits, state)

        async def interpret(messages):
            shown = json.loads(messages[-1]["content"])["options"]
            assert shown["1"]["skill"] == "walk_out_of_obstacle"
            agent.options = peer_help.options(exits[:1], state)
            return ModelReply(json.dumps(dict(option=1, actions=[])))

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(agent.player.receive("I escaped the blocked area on foot.", "whisper"))
        await agent.job
        plan = next(iter(agent.plans.values()))
        assert plan["actions"] == [dict(skill="walk_out_of_obstacle", args={}, local=True)]
        assert plan["quest"] is None

    asyncio.run(run())


def test_overlay_stops_waiting_after_abstention_including_after_restart(tmp_path):
    async def run():
        agent = create(tmp_path, ("", ""))
        agent.verified[3] = dict(item="Pearl", source="Tide Crab")
        await agent.hear(agent.player.receive(QUESTION, "whisper"))
        assert agent.exchange["phase"] == "Answer queued"
        assert create(tmp_path).exchange == agent.exchange
        queued = agent.exchange.copy()
        await agent.job
        assert not agent.player.sent
        assert not agent.exchange
        assert not create(tmp_path).exchange
        # Upgrade a mailbox saved by a worker with the stale display bug.
        saved = json.loads(agent.box.read_text())
        agent.box.write_text(json.dumps(dict(saved, exchange=queued)))
        assert not create(tmp_path).exchange

    asyncio.run(run())


@pytest.mark.parametrize(
    "follow", ["where'd you see them?", "were they hard to fight?", "/invite Mira"]
)
def test_thread_followup_reuses_interpretation_and_survives_restart(tmp_path, follow):
    async def run():
        agent = create(tmp_path, (QUESTION, ""))
        p = agent.player
        p.state["quests"][1]["title"] = "Find pearls"
        agent.ask(p.state)
        await agent.job

        async def read(messages):
            assert agent.voice in messages[0]["content"]
            return ModelReply(
                json.dumps(
                    dict(item="Pearl", source="Tide Crab", message="", actions=[], respond=follow)
                )
            )

        agent.interpreter = SimpleNamespace(complete=read)
        await agent.hear(p.receive(REPLY, "whisper"))
        await agent.job
        if follow.startswith("/"):
            assert len(p.sent) == 1
            return
        assert p.sent[-1] == ("Mira", follow)
        again = ItemAdvice(p, lambda *a, **kw: None, agent.path, "test", backend=Writer())
        assert again.voice == agent.voice
        calls = []

        async def resume(messages):
            calls.append(json.loads(messages[1]["content"]))
            return ModelReply(
                json.dumps(
                    dict(target="Tide Crab", map_id=1, x=-55, y=210, z=13, actions=[], respond="")
                )
            )

        again.interpreter = SimpleNamespace(complete=resume)
        await again.hear(p.receive("Tide Crab on map 1 (-55, 210, 13)", "whisper"))
        await again.job
        assert calls[0]["earlier_chat"] == [[QUESTION, REPLY]]
        assert calls[0]["question"] == follow
        assert len(p.sent) == 2

    asyncio.run(run())


def test_local_world_xyz_uses_question_map_and_rejects_invented_values():
    from wowswarm.evaluation.quest_directions import parse_point

    reply = "Head to the Strand at -1067.89 -4778.09 17.36"
    row = dict(target="Strand", point=dict(map=None, x=-1067.89, y=-4778.09, z=17.36))
    assert parse_point(row, reply, 0)["map_id"] == 0
    assert not parse_point(row, reply)
    assert not parse_point(row, reply.replace("17.36", "71.36"), 1)
    assert not parse_point(row, "map 0 " + reply, 1)
    assert not parse_point(dict(row, point=dict(row["point"], map=1)), reply, 1)


def test_general_whisper_waypoint_survives_reconnect_and_long_trip(tmp_path):
    async def run():
        q = "Stuck in the valley, where did you start?"
        a = "Go to Strand at -900 20 4 for more work."
        agent = create(tmp_path, (q, ""))
        state = agent.player.state
        state["character"]["position"] = dict(x=0, y=20, z=4)
        ledger = agent.ledger = stalled(state)
        agent.ask(state)
        await agent.job

        async def interpret(messages):
            assert json.loads(messages[-1]["content"])["reply"] == a
            return ModelReply(
                json.dumps(
                    dict(
                        target="Strand",
                        point=dict(map=None, x=-900, y=20, z=4),
                        option=0,
                        actions=[],
                    )
                )
            )

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(agent.player.receive(a, "whisper"))
        await agent.job
        agent = create(tmp_path)
        agent.player.state = state
        agent.ledger = ledger
        ledger.observe(
            dict(t=300, seconds_without_progress=0, level=4, xp=0, quests=[], blockers=[])
        )
        planner = LocalQuestPlanner(sustained=True)
        planner.adventure.advice = agent
        for i in range(1, 10):
            assert agent.search_region((1, None, "strand")).center == (-900, 20)
            choice, _ = planner.choose(
                state,
                [],
                {"approach_known_target": ("target", []), "talk": ("target", [])},
                lambda name: STARTER_EFFECTS.get(name, ()),
            )
            assert choice.skill == "explore_for" and choice.inputs == {"target": "Strand"}
            state["character"]["position"]["x"] -= 100
            agent.attempted(None, "Strand")
            status = "needs_replan" if i == 3 else "progress"
            agent.result(
                choice.skill, choice.inputs, status, [dict(kind="moved", status="verified")]
            )
            if i == 3:
                agent = create(tmp_path)
                agent.player.state = state
                agent.ledger = ledger
                planner.adventure.advice = agent
                ledger.observe(
                    dict(t=320, seconds_without_progress=0, level=4, xp=5, quests=[], blockers=[])
                )
            if i == 9:
                state["character"]["location"] = dict(zone="Valley", subzone="Strand")
            agent.ask(state)
        assert not agent.directions and not agent.plans
        assert agent.contacts["0xB"]["helped"] == 1

    asyncio.run(run())


def test_item_source_waypoint_retires_after_stalled_search_without_loot_credit(tmp_path):
    async def run():
        agent = create(tmp_path, (QUESTION, ""))
        p = agent.player
        p.state["quests"][1]["title"] = "Find pearls"
        p.state["character"]["position"] = dict(x=0, y=0, z=0)
        agent.ask(p.state)
        await agent.job

        async def interpret(messages):
            return ModelReply(
                json.dumps(
                    dict(
                        item="Pearl",
                        source="Tide Crab",
                        target="Tide Crab",
                        point=dict(map=None, x=-120, y=200, z=3),
                        actions=[],
                        option=0,
                    )
                )
            )

        agent.interpreter = SimpleNamespace(complete=interpret)
        await agent.hear(p.receive(REPLY + " Try -120 200 3.", "whisper"))
        await agent.job
        key, _, step = next(agent.suggestions(p.state))
        assert step == dict(skill="explore_for", args=dict(target="Tide Crab"))
        assert agent.search_region((1, 1, "tide crab")).center == (-120, 200)
        agent.attempted(1, "Tide Crab")
        for _ in range(6):
            agent.selected(key, SimpleNamespace(skill=step["skill"], inputs=step["args"]), None)
            agent.attempted(1, "Tide Crab")
            agent.result("explore_for", step["args"], "needs_replan", [])
        agent.ask(p.state)
        assert not agent.plans and not agent.directions
        assert not agent.verified and not agent.contacts["0xB"]["helped"]

    asyncio.run(run())


def test_shared_model_reports_specific_blocker_and_recipient():
    from wowswarm.dashboard import shared_model

    focus = dict(quest="Quest", subject="Camp", reason="missing_target")
    row = dict(
        phase="ask",
        channel="whisper",
        audience={"42": "Abby"},
        help=True,
        objective=dict(focus=focus),
    )
    assert shared_model.message(row) == ("Asking Abby", "Quest · Camp · missing target")
    assert shared_model.blocker({}, ["bags_full"]) == "bags full"


def test_expanded_evidence_keeps_multiple_targets_and_observed_service_providers(tmp_path):
    from wowswarm.client.objects import UNIT_NPC_FLAG_VENDOR
    from wowswarm.evaluation import peer_help
    from wowswarm.runtime.memory import AgentMemory

    memory = AgentMemory(tmp_path / "memory.sqlite", "0xA", tmp_path / "episodes")
    player = Player()
    player.state["nearby"] += [
        dict(
            type="creature",
            name=name,
            guid=guid,
            entry=i,
            position=dict(x=i, y=2, z=1),
            npc_flags=flags,
            alive=True,
        )
        for i, (name, guid, flags) in enumerate(
            [("River House", "0xC", 2), ("Mina", "0xD", UNIT_NPC_FLAG_VENDOR)], 1
        )
    ]
    memory.observe_snapshot(player.state)
    agent = ItemAdvice(
        player, lambda *a, **kw: None, tmp_path / "items.json", "test", memory=memory
    )
    assert {
        m.context_length for m in (agent.backend, agent.chat, agent.helper, agent.interpreter)
    } == {32768}
    path = tmp_path / "decisions.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                dict(
                    t=i,
                    kind="step",
                    action="sell",
                    args=dict(target=f"Seller {i}"),
                    result="sale confirmed" * 40,
                    status="done",
                    effects=[dict(kind="sold", status="verified")],
                )
            )
            for i in range(120)
        )
    )
    from wowswarm.evaluation.quest_directions import places

    assert {p["name"] for p in places(memory, "River House or Mina?")} >= {"River House", "Mina"}
    records = peer_help.evidence(path, memory, "Is there a shop near River House?", "0xB")
    assert len(json.dumps(dict(enumerate(records, 1)))) <= 22000
    assert len({r["args"]["target"] for r in records if r.get("action") == "sell"}) > 14
    assert next(r for r in records if r.get("name") == "Mina")["services"] == ["vendor"]
    sighting = next(r for r in records if r.get("name") == "River House")
    assert not agent._supports_answer("other", sighting, "I sold my stuff here.")


def test_quest_report_outlives_chat_and_stays_unverified(tmp_path):
    agent = create(tmp_path)
    agent.reports["1/Pearl"] = "Tide Crab"
    agent._save()
    agent = create(tmp_path)
    state = agent.player.state
    planner = LocalQuestPlanner(sustained=True)
    planner.adventure.advice = agent
    offers = []
    planner.adventure.candidates(
        state,
        {1: [{"kind": "item", "name": "Pearl", "entry": 3}]},
        {},
        {"tide crab": dict(map_id=1, position=dict(x=30, y=10, z=0))},
        lambda name, args, *a, **kw: offers.append((name, args)),
    )
    assert ("approach_known_target", {"target": "tide crab"}) in offers
    assert not agent.verified and not agent.leads
