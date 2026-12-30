"""Bind the trained action vocabulary only to entities the player knows."""

from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.objects import UNIT_NPC_FLAG_QUESTGIVER
from wowswarm.client.quests import ready_for_turn_in

from .local_actions import item_bindings
from .quest_actions import action, pair
from .quest_dataset import text


def candidates(state, info, complete, sightings):
    if complete:
        for unit in [*state["nearby"], *state.get("minimap_turn_ins", ())]:
            if unit.get("name") and (
                unit.get("approx_yards") is not None
                or (
                    unit.get("alive")
                    and (
                        (unit.get("npc_flags") or 0) & UNIT_NPC_FLAG_QUESTGIVER
                        or unit.get("quest_marker")
                        in ("yellow_question_mark", "blue_question_mark")
                    )
                )
            ):
                yield action("turn_in", unit["name"]), unit, None
        for name, seen in sightings.items():
            if (
                seen.get("map_id") == state["character"]["map_id"]
                and (seen.get("npc_flags") or 0) & UNIT_NPC_FLAG_QUESTGIVER
            ):
                yield action("turn_in", name), {}, None
        return

    filled = {
        r.get("creature_id") or r.get("gameobject_id")
        for r in info.get("objectives") or ()
        if (r.get("kill_count") or r.get("gameobject_count") or 0) > 0
        and (r.get("server_count") or 0) >= (r.get("kill_count") or r.get("gameobject_count"))
    }
    for u in sorted(state["nearby"], key=lambda u: u.get("distance", 0)):
        if u.get("type") not in ("creature", "gameobject") or not u.get("name"):
            continue
        if u.get("entry") and u["entry"] in filled:
            continue
        alive = u.get("alive", True)
        if (
            u["type"] == "creature"
            and alive
            and u.get("claim") != "other"
            and not combat_target_blocker(u)
        ):
            yield action("fight", u["name"]), u, None
    for tool, unit in item_bindings(state):
        if unit and unit.get("entry") and unit["entry"] in filled:
            continue
        activation = tool["activation"]
        target = unit or dict(name="self", guid="self", distance=0)
        yield (
            action(
                "use",
                target["name"],
                target.get("alive", True),
                tool["name"],
                activation.get("description") or "",
                bool(unit and activation.get("implicit")),
            ),
            target,
            tool,
        )


def bindings(state, sightings, scores, entries):
    """Keep competing proposed fights so experience can reorder them."""
    offered = {c["quest"]: c["target"] for c in entries if c["action"] == "turn_in"}
    missing = {}
    ranked = {}
    fights = {}
    for q, status in state["quest_log"].items():
        info = state["quests"].get(q, {})
        if status.get("failed") or not info.get("objective_text"):
            continue
        # Server dialogue can offer a reward without setting the packed quest bit.
        complete = ready_for_turn_in(state, q) or q in offered
        doc = text(
            dict(
                title=info.get("title"),
                objective=info["objective_text"],
                details=info.get("details"),
                lines=info.get("objective_texts") or [],
            )
        )
        options = candidates(state, info, complete, sightings)
        if q in offered:
            target = offered[q]
            source = next(
                (u for u in state["nearby"] if target in (u.get("guid"), u.get("name"))), {}
            )
            options = [(action("turn_in", source.get("name") or target), source, None)]
        for candidate, unit, item in options:
            key = pair(doc, complete, candidate)
            if key not in scores:
                missing[key] = None
                continue
            if candidate["skill"] == "fight":
                fights.setdefault(q, {}).setdefault((key, unit.get("entry")), (scores[key], unit))
            if q not in ranked or scores[key] > ranked[q][0]:
                ranked[q] = scores[key], candidate, unit, item
    return ranked, fights, list(missing)
