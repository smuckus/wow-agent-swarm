import json

from wowswarm.evaluation.mob_labels import MobLabels
from wowswarm.evaluation.quest_skills import combat_target


def test_tags_bind_exactly_and_never_follow_a_duplicate_name(tmp_path):
    path = tmp_path / "mob-label-sequence"
    labels = MobLabels(path)
    first = {
        "guid": "0xA",
        "type": "creature",
        "name": "Kobold Vermin",
        "alive": True,
        "distance": 6,
        "position": {"x": 1},
    }
    second = {**first, "guid": "0xB", "distance": 4}
    snapshot = {"character": {}, "nearby": [first, second]}
    rows = labels.offer(snapshot)
    second_tag, first_tag = (row["tag"] for row in rows)
    assert second_tag != first_tag
    assert labels.resolve(first_tag.lower(), snapshot) == first["guid"]
    assert labels.resolve(second_tag, snapshot) == second["guid"]

    first["alive"] = False
    assert labels.resolve(first_tag, snapshot) is None
    assert labels.resolve(second_tag, snapshot) == second["guid"]
    assert combat_target(snapshot, first["guid"]) is None
    assert labels.resolve(first_tag, {**snapshot, "nearby": [second]}) is None

    first["alive"] = True
    assert labels.offer(snapshot)[1]["tag"] == first_tag
    prompt = {"task_observations": {"mob_targets": rows[:1]}}
    labels.retain_prompt_tags([{"role": "user", "content": json.dumps(prompt)}])
    assert labels.resolve(first_tag, snapshot) is None

    restarted = MobLabels(path)
    assert restarted.offer({"character": {}, "nearby": [second]})[0]["tag"] not in {
        first_tag,
        second_tag,
    }
    assert restarted.resolve(first_tag, snapshot) is None
    assert restarted.resolve(second_tag, snapshot) is None


def test_noncombat_npcs_are_neither_offered_nor_resolved(tmp_path):
    from wowswarm.client.objects import UNIT_NPC_FLAG_QUESTGIVER

    labels = MobLabels(tmp_path / "sequence")
    creature = {
        "guid": "0xA",
        "type": "creature",
        "name": "Forest creature",
        "alive": True,
        "distance": 6,
        "position": {"x": 1},
        "static_faction_reaction": "neutral",
    }
    questgiver = {
        **creature,
        "guid": "0xB",
        "npc_flags": UNIT_NPC_FLAG_QUESTGIVER,
        "static_faction_reaction": None,
    }
    friendly = {**creature, "guid": "0xC", "static_faction_reaction": "friendly"}
    hostile = {**questgiver, "guid": "0xD", "static_faction_reaction": "hostile"}
    snapshot = {"character": {}, "nearby": [questgiver, friendly, creature, hostile]}
    rows = labels.offer(snapshot)
    assert [row["reaction"] for row in rows] == ["neutral", "hostile"]
    original = rows[0]["tag"]
    assert labels.resolve(original, snapshot) == creature["guid"]
    creature["static_faction_reaction"] = "friendly"
    assert labels.resolve(original, snapshot) is None
