import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

from wowswarm.client.events import ObservationStream
from wowswarm.client.journal import Journal
from wowswarm.runtime.encounters import EncounterContext, EncounterLearning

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


def saved(learner):
    with closing(sqlite3.connect(learner.path)) as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT payload FROM encounters")]


def run_contact(learner, index, tactic=None):
    now = index * 100
    actor = f"new-entity-{index}"
    state = view(combat=True, attackers=[actor], x=index * 1000)
    learner.observe(state, now=now)
    tactic = tactic or learner.recommend(CONTACT, ("fight", "retreat"), "fight")
    learner.choose(CONTACT, tactic, target=actor, now=now + 1)
    if tactic == "fight":
        learner.observe(view(alive=False), now=now + 3)
        learner.observe(view(), [{"kind": "resurrected"}], now=now + 6)
    else:
        learner.observe(view(), now=now + 3)
    learner.observe(view(), [{"kind": "xp_gained", "total_exp": 13}], now=now + 9)
    return tactic


def new_learner(directory, **options):
    return EncounterLearning(directory, clearance_seconds=2, followup_seconds=15, **options)


def test_whole_encounter_records_route_pull_death_and_useful_recovery(tmp_path):
    async def scenario():
        learner = new_learner(tmp_path)
        learner.observe(view(), now=0)
        route = [[15, 5, 3], [19, 7, 3]]
        learner.choose(APPROACH, "proceed", target="lead", route=route, now=0)
        learner.observe(view(combat=True, attackers=["lead"], x=19), [incoming("lead", 1)], now=2)
        learner.choose(CONTACT, "fight", target="lead", now=3)
        reinforcement = incoming("reinforcement", 2)
        learner.observe(
            view(combat=True, attackers=["lead", "reinforcement"], x=20),
            [reinforcement, reinforcement],
            now=4,
        )
        learner.choose(CONTACT, "retreat", route=[[15, 5, 3]], now=5)
        death = {"kind": "unit_changed", "guid": "player", "health": 0, "sequence": 3}
        premature = learner.episode_summary(view(alive=False), now=6)
        assert premature["deaths"] == 1
        assert premature["attacker_count"] == 2
        assert premature["additional_attacker_count"] == 1
        assert premature["choices"][0]["context"]["phase"] == "approach"
        assert premature["choices"][-1]["tactic"] == "retreat"
        learner.observe(view(alive=False), [death, death], now=6)
        assert learner.episode_summary(view(alive=False), now=6)["id"] == premature["id"]
        learner.observe(
            view(alive=False),
            [{"kind": "unit_changed", "guid": "player", "health": 1, "sequence": 4}],
            now=7,
        )
        learner.choose(RECOVERY, "reclaim", target="corpse", now=8)
        learner.observe(view(), [{"kind": "resurrected", "sequence": 5}], now=12)
        receipt = {"kind": "crafted", "recipe": 7, "sequence": 6}
        learner.observe(view(), [receipt, receipt], now=16)

        contextual = learner.episode_summary(view(), now=17)
        assert contextual["outcome"] == "returned_to_work"
        assert contextual["progress"][0]["kind"] == "crafted"
        assert contextual["id"] == premature["id"]
        assert learner.episode_summary(view(), now=30) == {}
        assert learner.episode_summary(view(alive=False), now=17) == {}
        newcomer = view()
        newcomer["character"]["guid"] = "different-player"
        learner.observe(newcomer, now=18)
        assert learner.episode_summary(newcomer, now=18) == {}

        await learner.flush()
        [record] = saved(learner)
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

        learner.recommend(CONTACT, ("fight", "retreat"), "fight")
        stats = learner.summary()["last_comparison"]["options"]
        assert stats["fight"]["interrupted"] == 1
        assert stats["fight"]["deaths"] == 0
        assert stats["retreat"]["opportunities"] == 0
        assert stats["fight"]["safe_progress"] == stats["retreat"]["safe_progress"] == 0
        assert stats["fight"]["new_pulls"] == 1
        assert stats["retreat"]["new_pulls"] == 0
        learner.recommend(RECOVERY, ("reclaim", "defer"), "reclaim")
        assert learner.summary()["last_comparison"]["options"]["reclaim"]["safe_progress"] == 1

    asyncio.run(scenario())


def test_starter_learns_to_try_and_then_prefer_a_tactic_from_its_own_experience(tmp_path):
    async def scenario():
        directory = tmp_path / "experienced"
        learner = new_learner(directory)
        assert [run_contact(learner, index) for index in range(2)] == ["fight"] * 2
        for _ in range(5):
            assert learner.recommend(CONTACT, ("fight", "retreat"), "fight") == "retreat"
        assert learner.summary()["changed_tactics"] == 0
        assert run_contact(learner, 2) == "retreat"
        assert learner.summary()["changed_tactics"] == 1
        assert learner.summary()["last_comparison"]["basis"] == "risk_avoidance"
        for index in range(3, 15):
            run_contact(learner, index, "fight" if index % 2 else "retreat")
        await learner.flush()
        assert {row["choices"][0]["target"] for row in saved(learner)} == {
            f"new-entity-{index}" for index in range(15)
        }

        learned = new_learner(directory, learn=False)
        control = new_learner(directory, use_experience=False)
        fresh = new_learner(tmp_path / "fresh")
        await asyncio.gather(learned.load(), control.load(), fresh.load())
        unseen = replace(CONTACT, health_fraction=0.55, level_delta=0)
        for alternative in (learned, control, fresh):
            alternative.observe(view(combat=True, attackers=["unseen"], x=300_000), now=2500)
        assert learned.recommend(unseen, ("fight", "retreat"), "fight") == "retreat"
        assert learned.summary()["last_comparison"]["basis"] == "estimated_advantage"
        assert learned.summary()["changed_tactics"] == 0
        for _ in range(5):
            learned.choose(unseen, "retreat", target="unseen", now=2501)
        assert learned.summary()["changed_tactics"] == 1
        assert control.recommend(unseen, ("fight", "retreat"), "fight") == "fight"
        assert fresh.recommend(unseen, ("fight", "retreat"), "fight") == "fight"
        assert learned.recommend(unseen, ("fight",), "fight") == "fight"
        assert learned.recommend(
            replace(unseen, threat_count=1, level_delta=-4), ("fight", "retreat"), "fight"
        ) == ("fight")
        assert fresh.summary()["contexts"] == 0

    asyncio.run(scenario())


def test_avoiding_contact_is_useful_only_when_work_resumes(tmp_path):
    async def scenario():
        learner = new_learner(tmp_path, use_experience=False)
        for index in range(8):
            now = index * 100
            learner.observe(view(), now=now)
            learner.choose(APPROACH, "defer", target="pack", now=now)
            learner.observe(view(), now=now + 1)
            learner.observe(view(), [{"kind": "move_finished"}], now=now + 18)
        learner.observe(view(), now=1000)
        learner.choose(APPROACH, "defer", target="different-pack", now=1000)
        learner.observe(view(), now=1001)
        replacement = replace(APPROACH, threat_count=1)
        learner.choose(replacement, "proceed", target="isolated", now=1004)
        learner.observe(
            view(combat=True, attackers=["isolated"]), [incoming("isolated", 1)], now=1006
        )
        learner.observe(view(), now=1008)
        learner.observe(view(), [{"kind": "xp_gained", "total_exp": 0}], now=1010)
        learner.observe(view(), [{"kind": "quest_kill", "quest_id": 7}], now=1011)
        await learner.flush()
        record = saved(learner)[-1]
        assert [row["tactic"] for row in record["choices"]] == ["defer", "proceed"]
        assert record["returned_to_work"]
        assert record["progress"][0]["kind"] == "quest_kill"
        learner.recommend(APPROACH, ("proceed", "defer"), "proceed")
        history = learner.summary()["last_comparison"]["options"]["defer"]
        assert history["resolved"] == 9
        assert history["safe_progress"] == 1
        assert history["new_pulls"] == 0

    asyncio.run(scenario())


def test_unproductive_escape_can_reduce_risk_but_never_claim_measured_progress(tmp_path):
    async def scenario():
        learner = new_learner(tmp_path, use_experience=False)
        for index in range(8):
            run_contact(learner, index, "fight")
        for index in range(8, 16):
            now = index * 100
            learner.observe(view(combat=True, attackers=["lead"]), now=now)
            learner.choose(CONTACT, "retreat", target="lead", now=now)
            learner.observe(view(), now=now + 1)
            learner.observe(view(), now=now + 18)
        await learner.flush()

        frozen = new_learner(tmp_path, learn=False)
        await frozen.load()
        assert frozen.recommend(CONTACT, ("fight", "retreat"), "fight") == "retreat"
        assert frozen.summary()["last_comparison"]["basis"] == "risk_avoidance"
        options = frozen.summary()["last_comparison"]["options"]
        assert options["fight"]["deaths"] == 8
        assert options["retreat"]["deaths"] == 0
        assert options["retreat"]["safe_progress"] == 0

    asyncio.run(scenario())


def test_watcher_records_between_actions_and_learning_can_be_disabled(tmp_path):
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
        learner = new_learner(tmp_path, learn=False)
        player = Player()
        async with learner.watch(player):
            learner.choose(APPROACH, "proceed", target="lead")
            player.journal.record("attack_started", attacker="lead", target="player")
            player.snapshot_state = view(alive=False)
            player.journal.record("unit_changed", guid="player", health=0)
            player.journal.record("unit_changed", guid="player", health=0)
            async with asyncio.timeout(1):
                while learner.summary()["active"]["death_count"] == 0:
                    await asyncio.sleep(0.001)
        [record] = saved(learner)
        assert record["outcome"] == "session_ended"
        assert not record["progress_known"]
        assert not record["learnable"]
        assert record["survival_known"]
        assert len(record["deaths"]) == 1
        assert record["first_observed_attack"]["target"] == "player"
        fresh = new_learner(tmp_path)
        await fresh.load()
        assert fresh.summary()["contexts"] == 0
        assert fresh.summary()["completed"] == 1

    asyncio.run(scenario())


def test_failed_fight_followed_by_forced_retreat_is_not_a_retreat_trial(tmp_path):
    learner = new_learner(tmp_path)
    ctx = replace(CONTACT, threat_count=1, health_fraction=0.96)
    learner.observe(view(combat=True), now=0)
    learner.recommend(ctx, ["fight", "retreat"], "fight")
    learner.choose(ctx, "fight", now=1)
    learner.observe(view(combat=True), [incoming("one", 1)], now=2)
    learner.recommend(ctx, ["retreat"], "retreat", forced_reason="failed_fight")
    learner.choose(ctx, "retreat", now=3)
    learner.observe(view(combat=True), [incoming("two", 2)], now=4)
    learner.observe(view(), now=7)
    learner.observe(view(), [{"kind": "xp_gained", "total_exp": 10}], now=10)
    asyncio.run(learner.flush())
    [record] = saved(learner)
    assert [c["basis"] for c in record["choices"]] == ["baseline", "failed_fight"]
    assert record["choices"][0]["damage_taken"] == 4
    assert record["choices"][1]["offered"] == ["retreat"]
    assert learner.summary()["changed_tactics"] == 0
    for version in (1, 2):
        replay = new_learner(tmp_path)
        if version == 1:
            raw = json.loads(json.dumps(record))
            raw["schema_version"] = 1
            raw["choices"][1]["basis"] = "baseline"
        else:
            raw = record
        replay._include(raw)
        stats = replay.history.estimates(ctx, ["fight", "retreat"])
        assert stats["fight"]["interrupted"] == 1
        assert stats["fight"]["safe_progress"] == stats["fight"]["new_pulls"] == 0
        assert stats["retreat"]["opportunities"] == 0


def test_weighted_openings_transfer_smoothly_across_bands_without_crossing_phases(tmp_path):
    from wowswarm.runtime.tactic_learning import similarity

    sample = replace(CONTACT, threat_count=1, health_fraction=0.59, resource_fraction=0)
    test = replace(sample, health_fraction=0.58, resource_fraction=0.02)
    assert sample.bucket() != test.bucket()
    assert similarity(sample, test) > 0.99
    assert similarity(sample, replace(test, threat_count=3)) < 0.01
    assert similarity(sample, replace(test, phase="approach")) == 0
    assert (
        similarity(
            sample,
            replace(sample, health_fraction=0.64),
        )
        > 0.95
    )
    learner = new_learner(tmp_path, use_experience=False)
    for i in range(8):
        now = 100 * i
        learner.observe(view(combat=True), now=now)
        tactic = "retreat" if i % 2 else "fight"
        learner.choose(sample, tactic, assigned=True, now=now + 1)
        learner.observe(view(), now=now + 5)
        if tactic == "fight":
            learner.observe(view(), [{"kind": "xp_gained", "total_exp": 44}], now=now + 9)
        learner.observe(view(), now=now + 25)
    asyncio.run(learner.flush())
    experienced = new_learner(tmp_path, learn=False)
    asyncio.run(experienced.load())
    assert learner.recommend(test, ["fight", "retreat"], "retreat") == "retreat"
    assert experienced.recommend(test, ["fight", "retreat"], "retreat") == "fight"
    assert experienced.summary()["last_comparison"]["basis"] == "estimated_advantage"
    assert (
        experienced.recommend(replace(test, health_fraction=0.3), ["fight", "retreat"], "retreat")
        == "retreat"
    )
    assert experienced.recommend(test, ["retreat"], "retreat") == "retreat"


def test_exploration_is_safe_rate_limited_and_frozen_during_evaluation(tmp_path):
    sample = replace(CONTACT, threat_count=1, health_fraction=0.98)
    learner = new_learner(tmp_path)
    for i in range(8):
        now = 100 * i
        learner.observe(view(combat=True), now=now)
        learner.choose(sample, "fight", assigned=True, now=now + 1)
        learner.observe(view(), now=now + 3)
        learner.observe(view(), [{"kind": "xp_gained", "total_exp": 44}], now=now + 8)
    asyncio.run(learner.flush())
    frozen = new_learner(tmp_path, learn=False)
    asyncio.run(frozen.load())
    options = ["fight", "retreat"]
    assert frozen.recommend(sample, options, "fight") == "fight"
    for excluded in (
        replace(sample, health_fraction=0.65),
        replace(sample, exit_kind="unknown"),
        replace(sample, threat_count=2),
    ):
        assert learner.recommend(excluded, options, "fight") == "fight"
    assert learner.recommend(sample, options, "fight", allow_exploration=False) == "fight"
    for _ in range(3):
        assert learner.recommend(sample, options, "fight") == "retreat"
    assert learner.summary()["changed_tactics"] == 0
    learner.observe(view(combat=True), now=801)
    assert learner.choose(sample, "retreat", now=802) == "exploratory_trial"
    learner.observe(view(), now=805)
    learner.observe(view(), now=830)
    asyncio.run(learner.flush())
    restored = new_learner(tmp_path)
    asyncio.run(restored.load())
    assert restored.recommend(sample, options, "fight") == "fight"
