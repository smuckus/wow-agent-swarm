"""No game database, network, or model weights required."""

from wowswarm.evaluation.quest_dataset import annotate, families, gold, partition, scored, text


def row(key, **fields):
    result = dict(
        id=key,
        title=f"Quest {chr(65 + key)}",
        objective="",
        details="",
        links=[],
        exclusive=0,
        lines=[],
        labels={},
    )
    result.update(fields)
    return result


def test_only_visible_text_reaches_the_reader():
    quest = row(
        1,
        objective="Speak to Aster.",
        details="Hello!$B$BPlease help.",
        labels=dict(recipient=[dict(name="Aster")], item=[dict(name="Hidden Item")]),
    )
    example = annotate(quest)
    assert text(example) == "Quest B\nSpeak to Aster.\nHello!\n\nPlease help."
    assert gold(example)["recipient"] == {"aster"}
    assert example["flags"]["item"] and not gold(example)["item"]
    assert text(example) == text(dict(quest, labels={}, id=999, links=[75]))


def test_shared_roles_and_multiple_targets_without_inventing_tool_credit():
    example = annotate(
        row(
            1,
            objective="Bring the Ring to the Fairies and Wolves.",
            labels=dict(
                item=[dict(name="Ring")],
                supplied=[dict(name="Ring", activations=[91])],
                creature=[dict(name="Fairy"), dict(name="Wolves")],
            ),
        )
    )
    names = gold(example)
    assert names["item"] == names["supplied"] == {"ring"}
    assert names["creature"] == {"fairies", "wolves"}
    assert example["flags"]["activatable"]
    assert not scored(example, "tool_target")
    assert not scored(example, "recipient")
    assert scored(example, "creature")


def test_transitive_family_lock_and_split_do_not_depend_on_order():
    data = [
        row(1, objective="Bring 2 shells.", links=[-2]),
        row(2, links=[3]),  # empty bridge between chains
        row(3, title="Letters I", objective="Deliver a parcel.", exclusive=-9),
        row(4, objective="Bring 7 shells."),
        row(5, objective="Talk to the tailor.", exclusive=-9),
        row(6, title="Letters I", objective="Talk to the smith."),
        row(7, title="Different", objective="Inspect the square."),
    ]
    groups = families(data)
    assert groups[7] != groups[1]
    assert {groups[q] for q in range(1, 7)} == {1}

    def splits(rows):
        return {r["id"]: r["split"] for r in partition(rows)}

    result = splits(data)
    assert result == splits(data[::-1])
    assert 2 not in result
    assert len({result[q] for q in (1, 3, 4, 5, 6)}) == 1


def test_tool_and_counter_are_distinct_labels():
    example = annotate(
        row(
            1,
            objective="Use the Wand on Gatherers.",
            labels=dict(
                supplied=[dict(name="Wand", activations=[56])],
                tool_target=[dict(name="Gatherer", mode=1)],
            ),
        )
    )
    assert scored(example, "tool_target")
    assert gold(example)["tool_target"] == {"gatherers"}
    assert not example["flags"]["creature"]


def test_whole_probe_family_held_out_and_unknown_recipient_excluded():
    from wowswarm.evaluation.quest_dataset import PROBES

    examples = [
        row(1, objective="Deliver a note.", links=[min(PROBES)]),
        dict(row(2, objective="Collect a key."), id=min(PROBES)),
    ]
    test = list(partition(examples))
    assert len(test) == 2 and all(r["split"] == "test" for r in test)
    assert all(not scored(r, "recipient") for r in test)


def test_tool_comparison_uses_candidate_names_without_credit_for_other_roles():
    import runpy
    from pathlib import Path

    score = runpy.run_path(str(Path(__file__).parents[2] / "scripts/score-quest-reader.py"))
    example = annotate(
        row(
            1,
            objective="Use the Wand on Gatherers. Return to Aster.",
            labels=dict(
                recipient=[dict(name="Aster", kind="creature")],
                supplied=[dict(name="Wand", activations=[56])],
                tool_target=[
                    dict(name="Gatherer", kind="creature"),
                    dict(name="Unseen", kind="creature"),
                ],
            ),
        )
    )
    result = score["tool_probe"](example, ["Aster"])
    assert result["candidates"] == {"aster", "gatherer"}
    assert result["model"] == {"aster"}
    assert result["rules"] == result["gold"] == {"gatherer"}
    assert score["measure"]([(result["gold"], result["model"])])["exact"] == 0
