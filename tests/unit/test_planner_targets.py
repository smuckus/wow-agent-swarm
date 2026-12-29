from wowswarm.evaluation.planner_targets import (
    RejectedTargets,
    resolve_target,
    target_options,
    target_schema_options,
)


def creature(guid, name):
    return {"guid": guid, "name": name, "alive": True, "type": "creature"}


def test_duplicate_creatures_require_a_guid_even_for_fuzzy_matches():
    first = creature("0x700", "Kobold Vermin")
    second = creature("0x701", "Kobold Vermin")
    snapshot = {"nearby": [first, second]}
    options = target_options("fight", snapshot, ())
    assert target_schema_options(options) == ["0x700", "0x701"]
    for selector in ("Kobold Vermin", "Kobold Vermn"):
        match = resolve_target(selector, options)
        assert match.target is None
        assert match.identities == ("0x700", "0x701")
    assert resolve_target("0x701", options).target == "0x701"
    assert resolve_target(str(int("701", 16)), options).target == "0x701"
    assert resolve_target("0x703", options).target is None


def test_missing_target_stays_rejected_until_relevant_observation_changes(tmp_path):
    snapshot = {"character": {"map_id": 0}, "nearby": []}
    path = tmp_path / "rejected-targets.json"
    rejected = RejectedTargets(path)
    selector = "  Marshal   Dughn "
    feedback = "Observe the target or learn its position."
    observed = {"approach_known_target": ("target", ["Goldshire"])}
    options = target_options(
        "approach_known_target", snapshot, observed["approach_known_target"][1]
    )
    match = resolve_target(selector, options)
    assert not rejected.remember("approach_known_target", "target", selector, 0, match, feedback)
    assert rejected.remember("approach_known_target", "target", "marshal dughn", 0, match, feedback)
    rejected = RejectedTargets(path)
    assert [row.selector for row in rejected.active(snapshot, observed)] == ["marshal dughn"]
    observed["approach_known_target"][1].append("Innkeeper Farley")
    assert len(rejected.active(snapshot, observed)) == 1
    assert resolve_target(
        "Innkeeper Farley",
        target_options("approach_known_target", snapshot, observed["approach_known_target"][1]),
    ).target
    observed["approach_known_target"][1].append("Marshal Dughan")
    assert rejected.active(snapshot, observed) == []
    assert RejectedTargets(path).active(snapshot, observed) == []


def test_rejected_ambiguous_name_does_not_block_an_exact_creature():
    units = [creature("0x700", "Kobold Vermin"), creature("0x701", "Kobold Vermin")]
    snapshot = {"character": {"map_id": 0}, "nearby": units}
    rejected = RejectedTargets()
    options = target_options("fight", snapshot, ())
    match = resolve_target("Kobold Vermn", options)
    assert not rejected.remember("fight", "target", "Kobold Vermn", 0, match, "Use a GUID.")
    assert rejected.remember("fight", "target", "Kobold Vermin", 0, match, "Use a GUID.")
    assert len(rejected.active(snapshot, {})) == 1
    assert resolve_target("0x700", options).target == "0x700"
    units.pop()
    assert rejected.active(snapshot, {}) == []
    assert resolve_target("Kobold Vermn", target_options("fight", snapshot, ())).target == "0x700"


def test_corpse_approach_is_exact_and_does_not_steal_living_name():
    living = creature("0x10", "Fawn")
    corpse = creature("0x11", "Fawn") | dict(alive=False)
    options = target_options("approach_known_target", {"nearby": [corpse, living]}, ["Fawn"])
    assert resolve_target("Fawn", options).target == "0x10"
    assert resolve_target("0x11", options).target == "0x11"
