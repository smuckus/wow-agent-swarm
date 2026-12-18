"""Model-facing guidance from client-observed quest state."""

import math
import re


def quest_waypoint_hint(details: str) -> str:
    """Translate an explicit direction in the quest text to world axes."""
    match = re.search(
        r"\b(?:to the|head|go|travel|walk|run|follow(?: the road)?(?: to the)?)\s+"
        r"(north|south|east|west|northeast|northwest|southeast|southwest)\b",
        details,
        re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"\b(north|south|east|west)(?:ern)?\s+"
            r"(?:road|gate|gates|pass|tunnel|path|trail|border|woods|hills|lake|shore|end|side|part|direction)\b",
            details,
            re.IGNORECASE,
        )
    if not match:
        match = re.search(
            r"\b(northeast|northwest|southeast|southwest|north|south|east|west)\s+of\b",
            details,
            re.IGNORECASE,
        )
    if not match:
        return ""
    direction = match.group(1).lower()
    return (
        f' For an unseen destination {direction} of here, use '
        f'g.explore("{direction}", 60, stop_on_discovery=True) so the navigation mesh '
        "chooses a reachable walkable point."
    )


def quest_guidance(context: dict) -> str:
    """Describe quest opportunities from the current client observations."""
    client_state = context.get("client_state") or {}
    me = client_state.get("me") or {}
    active = context.get("active_quests") or []
    quest_sightings = (client_state.get("spatial") or {}).get("quest_sightings") or {}
    guidance = ""
    if active:
        lines = [
            "\n\nACCEPTED QUESTS:",
        ]
        last_giver = context.get("last_quest_giver")
        current_map = me.get("map")
        for quest in active[:10]:
            line = f"- Quest {quest['quest_id']} "
            if quest.get("title"):
                line += f"{quest['title']}: "
            line += quest.get("objective_text") or "Read g.quest_info for the objective."
            if quest.get("complete"):
                line += " [objectives complete; turn in]"
            if quest.get("speak_with"):
                names = quest["speak_with"]
                role = str(quest.get("speak_with_role") or "").casefold()
                if quest.get("complete"):
                    line += f" Turn in to: {', '.join(names)}."
                elif role == "turn_in":
                    line += (
                        f" Turn in after the objective is complete to: {', '.join(names)} "
                        "(do not return there yet)."
                    )
                elif role == "objective":
                    line += f" Seek: {', '.join(names)}."
                else:
                    line += f" Speak with: {', '.join(names)}."
                if (
                    (quest.get("complete") or role == "objective")
                    and
                    isinstance(last_giver, dict)
                    and last_giver.get("name") in names
                    and last_giver.get("map") == current_map
                    and all(
                        isinstance(last_giver.get(axis), (int, float)) for axis in ("x", "y", "z")
                    )
                ):
                    line += (
                        f" This client last observed {last_giver['name']} at "
                        f"({last_giver['x']}, {last_giver['y']}, {last_giver['z']})."
                    )
            if quest.get("kill_targets"):
                ids = ", ".join(
                    f"{target['creature_id']} x{target['count']}"
                    for target in quest["kill_targets"]
                )
                line += f" Kill creature entries: {ids}."
                if not quest.get("complete"):
                    entries = [target["creature_id"] for target in quest["kill_targets"]]
                    line += f" Use g.nearest(entry={entries}, alive=True, radius=150)."
                    info = client_state.get("quests", {}).get(quest["quest_id"], {})
                    if details := info.get("details"):
                        line += f" Quest directions: {details}{quest_waypoint_hint(details)}"
            if quest.get("item_targets"):
                ids = ", ".join(
                    f"{target['item_id']} x{target['count']}" for target in quest["item_targets"]
                )
                line += f" Required item entries: {ids}."
                if not quest.get("complete"):
                    info = client_state.get("quests", {}).get(quest["quest_id"], {})
                    if details := info.get("details"):
                        line += f" Quest details: {details}"
            if not quest.get("complete") and not quest.get("kill_targets"):
                info = client_state.get("quests", {}).get(quest["quest_id"], {})
                if hint := quest_waypoint_hint(info.get("details") or ""):
                    line += f" Quest direction hint:{hint}"
            if sightings := quest_sightings.get(quest["quest_id"]):
                known = ", ".join(
                    f"{s['name'] or s['entry']} {s['yards']} yd {s['bearing']} at "
                    f"({s['position']['x']}, {s['position']['y']}, {s['position']['z']})"
                    for s in sightings
                )
                line += f" Prior client sightings to check if out of view: {known}."
            lines.append(line)
        guidance += "\n".join(lines)
        completed = [quest for quest in active if quest.get("complete")]
        if completed:
            dialog = client_state.get("dialog") or {}
            turn_in_lines = [
                "\n\nAVAILABLE QUEST REWARDS:",
                "To collect a reward, allow time for travel. Within "
                "interaction range, call complete_quest(npc, quest_id) unless the reward "
                "offer is already open. Branch on reply.get('kind'): for 'request_items' "
                "with completable=true, call request_reward(npc, quest_id); for "
                "'offer_reward', call choose_reward(npc, quest_id, choice_index). "
                "The offer's result is 'opened'. The hand-in succeeds on 'rewarded'.",
            ]
            visible_names = {
                unit.get("name") for unit in client_state.get("visible_quest_givers", [])
            }
            for quest in completed:
                targets = quest.get("speak_with") or []
                names = ", ".join(targets) or "the quest turn-in NPC"
                quest_id = quest["quest_id"]
                turn_in_lines.append(
                    f"- Quest {quest_id} {quest.get('title', '')}: speak with {names}."
                )
                if dialog.get("kind") == "offer_reward" and dialog.get("quest_id") == quest_id:
                    turn_in_lines.append(
                        "  A reward offer is already open. Select a choice and issue a fresh "
                        "run_policy with:\n"
                        "async def policy(g, choice=0):\n"
                        "    return await g.choose_reward("
                        f"{dialog['guid']}, {quest_id}, choice)"
                    )
                elif targets and not visible_names.intersection(targets):
                    if (
                        isinstance(last_giver, dict)
                        and last_giver.get("name") in targets
                        and last_giver.get("map") == current_map
                        and all(
                            isinstance(last_giver.get(axis), (int, float))
                            for axis in ("x", "y", "z")
                        )
                    ):
                        turn_in_lines.append(
                            "  OUT-OF-VIEW TURN-IN TARGET. If g.nearest returns None, first "
                            f"move with await g.move_to({last_giver['x']}, {last_giver['y']}, "
                            f"{last_giver['z']}) and then look again."
                        )
                    else:
                        info = client_state.get("quests", {}).get(quest_id, {})
                        detail = info.get("details") or quest.get("objective_text") or ""
                        turn_in_lines.append(
                            "  Turn-in NPC outside view. Choose a waypoint following the "
                            "quest directions and move there before searching again. "
                            "For a direction with no landmark visible, take a bounded "
                            "step from g.me['position'] (+x north, +y west). "
                            f"Quest directions: {detail}{quest_waypoint_hint(detail)}"
                        )
            guidance += "\n".join(turn_in_lines)
    else:
        available_visible = [
            unit
            for unit in client_state.get("visible_quest_givers", [])
            if unit.get("quest_marker") == "yellow_exclamation"
        ]
        current_map = (client_state.get("me") or {}).get("map")
        fallback = None
        description = ""
        last_giver = context.get("last_quest_giver")
        initial = context.get("initial_position")
        if (
            isinstance(last_giver, dict)
            and last_giver.get("available") is True
            and last_giver.get("map") == current_map
        ):
            fallback = last_giver
            description = f"last observed quest giver {last_giver.get('name', '')}".strip()
        elif isinstance(initial, dict) and initial.get("map") == current_map:
            fallback = initial
            description = "observed starting position"
        if available_visible:
            giver = min(available_visible, key=lambda unit: unit.get("distance", math.inf))
            guidance += (
                "\n\nAVAILABLE QUEST GIVER:\n"
                f"{giver.get('name', 'A quest giver')} is visible with yellow_exclamation, "
                "and may offer a quest. To see the offer, move into range and call talk_to."
            )
        elif fallback is not None:
            guidance += (
                "\n\nNO QUEST GIVER VISIBLE:\n"
                f"If seeking a quest, the {description} is at "
                f"({fallback['x']}, {fallback['y']}, {fallback['z']})."
            )
    return guidance
