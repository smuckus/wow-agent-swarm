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
