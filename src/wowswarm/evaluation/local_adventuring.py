"""Starter preferences for sustained local play, based only on player observations."""

import math
import time
from collections import deque
from typing import NamedTuple

from wowswarm.client.factions import combat_target_blocker
from wowswarm.runtime.exposure import rest_interruption
from wowswarm.runtime.objective_outcomes import remaining
from wowswarm.runtime.services import repair_shortfall, service_context, spare_junk

from .quest_skills import PARTIAL_APPROACH, coordinates, is_loot_target, visible


def _missing(char, key):
    maximum = char.get("max_" + key)
    return 1 - char[key] / maximum if maximum and char.get(key) is not None else 0


def _upgrade(row):
    if row.get("broken") or row.get("eligibility") != "eligible" or not row.get("call"):
        return False
    if row.get("adds_slots"):
        return True
    changes = row.get("stat_changes", {})
    if any(v < 0 for v in changes.values()) or row.get("also_replaces_off_hand"):
        return False
    return bool(any(v > 0 for v in changes.values()) or row.get("currently_equipped") == [None])


class PartialPath(NamedTuple):
    stamp: float
    map_id: int
    name: str
    goal: tuple[float, float, float]
    stop: tuple[float, float, float]
    repeated: bool


PARTIAL_PATH_TTL = 180
REPEATED_PARTIAL_PATH_TTL = 900


class Adventuring:
    """Ground optional work, record unmet prerequisites and retain private evidence."""

    def __init__(self):
        self.trainers = set()
        self.sources = {}
        self.advice = None
        self.consultant = None
        self.trace = deque(maxlen=12)
        self.deaths = deque(maxlen=12)
        self.last_progress = None
        self.progress_at = None
        self.stall_seconds = 90
        self.alive = True
        self.blockers = []
        self.context = {}
        self.last_error = None
        self.partial_paths: dict[str, PartialPath] = {}
        self.blocked_rewards: dict[int, tuple[int, str]] = {}

    def unavailable_approaches(self, state, now):
        """Don't rediscover a stationary NPC just to walk back to the same dead end."""
        char = state["character"]
        blocked = set()
        for guid, (stamp, map_id, name, goal, stop, repeated) in list(self.partial_paths.items()):
            unit = visible(state, guid)
            if (
                now - stamp >= (REPEATED_PARTIAL_PATH_TTL if repeated else PARTIAL_PATH_TTL)
                or map_id != char["map_id"]
                or (unit and unit.get("distance", math.inf) <= 4)
                or (
                    unit
                    and unit.get("position")
                    and math.dist(coordinates(unit["position"]), goal) > 2
                )
            ):
                del self.partial_paths[guid]
                continue
            if repeated:
                blocked.add(guid.casefold())
                if not any(
                    u["guid"] != guid and (u.get("name") or "").casefold() == name.casefold()
                    for u in state["nearby"]
                ):
                    blocked.add(name.casefold())
                self.blockers.append(dict(reason="partial_approach", target=name, stop=stop))
        return blocked

    def observe_result(self, action, args, before, after, status, result, *, loot_events=None):
        self.last_error = (
            dict(reason="action_failed", action=action, args=args, status=status, detail=result)
            if status in {"needs_replan", "failed", "interrupted"}
            else None
        )
        if (
            action == "turn_in"
            and status == "needs_replan"
            and result in ("inventory_full", "quest_failed_inventory_full")
            and (free := (after.get("storage_capacity") or {}).get("free_slots")) is not None
        ):
            # One empty slot can still be too few for the whole reward.
            self.blocked_rewards[args["quest"]] = (free, args["target"].casefold())
        if (
            status == "needs_replan"
            and result in (PARTIAL_APPROACH, "no route")
            and action in {"approach_known_target", "talk"}
            and args.get("target")
            and (npc := visible(before, args["target"], alive=True))
            and npc.get("name")
            and npc.get("position")
            and after["character"].get("position")
        ):
            now = time.monotonic()
            guid = npc["guid"]
            map_id = before["character"]["map_id"]
            goal = coordinates(npc["position"])
            stop = coordinates(after["character"]["position"])
            previous = self.partial_paths.get(guid)
            repeated = bool(
                previous
                and now - previous.stamp < PARTIAL_PATH_TTL
                and map_id == previous.map_id
                and math.dist(previous.goal, goal) <= 2
                and math.dist(previous.stop, stop) <= 3
            )
            self.partial_paths[guid] = PartialPath(now, map_id, npc["name"], goal, stop, repeated)
        if action == "explore_for" and self.advice and status != "interrupted":
            self.advice.attempted(args.get("quest"), args.get("target"))
        if action != "loot" or status != "done":
            return
        source = next((u for u in before["nearby"] if u["guid"] == args["target"]), None)
        if not source or not source.get("name"):
            return
        # Only attribute a quest-item gain during this exact loot attempt.
        for quest in before["quest_log"].keys() & after["quest_log"].keys():
            old = {
                r["entry"]: r["left"]
                for r in remaining(before["quests"].get(quest, {}), before["quest_log"][quest])
                if r["kind"] == "item"
            }
            for row in after["quests"].get(quest, {}).get("objectives") or ():
                entry = row.get("required_item_id")
                if (
                    entry in old
                    and (row.get("required_item_count") or 0) - (row.get("inventory_count") or 0)
                    < old[entry]
                ):
                    if self.advice or loot_events is not None:
                        receipt = next(
                            (
                                e
                                for e in loot_events or ()
                                if e.get("event_source") == "SMSG_LOOT_RESPONSE"
                                and e.get("guid") == int(source["guid"], 16)
                                and (e.get("loot_source") or {}).get("name") == source["name"]
                                and any(i["item"] == entry for i in e["items"])
                            ),
                            None,
                        )
                        if not receipt:
                            continue
                        if self.advice:
                            self.advice.record(
                                quest, entry, row.get("item_name"), source["name"], receipt
                            )
                    self.sources[entry] = source["name"]

    def observe(self, state, now, *, focus_quest=None):
        self.blockers = [self.last_error] if self.last_error else []
        self.last_error = None
        char = state["character"]
        log = state["quest_log"]
        free = (state.get("storage_capacity") or {}).get("free_slots")
        for quest, (slots, target) in list(self.blocked_rewards.items()):
            if quest not in log or (free is not None and free > slots):
                del self.blocked_rewards[quest]
            else:
                self.blockers.append(dict(reason="reward_needs_space", quest=quest, target=target))
        needs = {
            q: list(remaining(state["quests"].get(q, {}), status))
            for q, status in log.items()
            if focus_quest is None or q == focus_quest
        }
        counters = {
            q: (log[q].get("complete", False), [(r["kind"], r["entry"], r["left"]) for r in rows])
            for q, rows in needs.items()
        }
        progress = (char.get("level"), char.get("sheet", {}).get("xp") or 0, counters)
        key = progress if focus_quest is None else counters
        if self.last_progress != key:
            self.last_progress = key
            self.progress_at = now
            self.trace.clear()
        if self.alive and not char["alive"]:
            self.deaths.append(now)
        self.alive = char["alive"]
        elapsed = round(now - self.progress_at, 1)
        self.context = dict(
            level=progress[0],
            xp=progress[1],
            seconds_without_progress=elapsed,
            quests=[
                dict(
                    id=q,
                    title=state["quests"].get(q, {}).get("title"),
                    complete=bool(log[q].get("complete")),
                    remaining=rows,
                )
                for q, rows in needs.items()
            ],
        )
        if focus_quest is not None:
            self.context["focus_quest"] = focus_quest
        if elapsed >= self.stall_seconds:
            self.blockers.append(dict(reason="no_xp_or_quest_progress", seconds=elapsed))
        if len(self.trace) >= 6 and len(set(self.trace)) <= 3:
            self.blockers.append(
                dict(reason="action_cycle", calls=len(self.trace), actions=sorted(set(self.trace)))
            )
        deaths = sum(t >= now - 300 for t in self.deaths)
        if deaths >= 2:
            self.blockers.append(dict(reason="repeated_deaths", count_5m=deaths))
        return needs

    def candidates(self, state, needs, selectors, sightings, offer):
        char = state["character"]
        inventory = state.get("inventory", ())
        full = state.get("storage_capacity", {}).get("free_slots") == 0
        if full:
            self.blockers.append(dict(reason="full_bags"))
        for row in state.get("equipment_options", ()):
            if _upgrade(row):
                offer("equip", dict(item=row["entry"]), "equipped")
        hazard = rest_interruption(state)
        if hazard and char.get("position") and not state.get("transport"):
            water = hazard in {"drowning", "exhausted", "losing breath"}
            offer("leave_water" if water else "walk_out_of_obstacle", {}, "moved")
        if not char.get("in_combat") and not hazard:
            injury = _missing(char, "health")
            if injury:
                offer("rest", {}, "healed")
            for item in state.get("consumables", ()):
                if item.get("call", {}).get("action") != "rest":
                    continue
                drink = item["effect"] == "Drink"
                deficit = _missing(char, "mana" if drink else "health")
                if deficit:
                    offer(
                        "rest",
                        dict(item=item["entry"]),
                        "mana_restored" if drink else "healed",
                    )

        offers = selectors.get("train", ("", ()))[1]
        for spell in offers:
            if type(spell) is int:
                offer("train", dict(offer=spell), "trained")
        for target in selectors.get("open_trainer", ("", ()))[1]:
            if (target, char.get("level")) not in self.trainers and char.get("money"):
                offer("open_trainer", dict(target=target), "trainer")

        junk = spare_junk(state)
        protected = {r["entry"] for rows in needs.values() for r in rows if r["kind"] == "item"}
        protected_stacks = {i["guid"] for i in inventory if i["entry"] in protected}
        junk = [i for i in junk if i["stack"] not in protected_stacks]
        if repair_shortfall(state):
            self.blockers.append(dict(reason="repair_shortfall"))
        services = service_context(state, sightings, needs_space=bool(self.blocked_rewards))
        for skill in ("sell", "repair"):
            service = services.get(skill)
            if not service or (skill == "sell" and not junk):
                continue
            for target in service.get("visible_targets", ()):
                if skill == "sell":
                    for row in junk:
                        offer(
                            "sell",
                            dict(target=target, item=row["stack"], count=row["count"]),
                            "sold",
                        )
                else:
                    for item in state.get("equipment", ()):
                        if item and item.get("broken") and item.get("slot_name"):
                            offer(
                                "repair",
                                dict(target=target, slot=item["slot_name"]),
                                "repaired",
                            )
            for contact in service.get("last_seen_goto", ()):
                offer("approach_known_target", dict(target=contact["target"]), "approached")
            if unknown := service.get("search_for"):
                self.blockers.append(dict(reason="missing_service", service=unknown))
                offer("explore_for", dict(target=unknown, target_kind="service"), "sighted")

        if self.advice:
            for key, tip in self.advice.directions.items():
                target = tip["target"]
                if (
                    key not in self.advice.plans
                    and tip.get("point")
                    and tip["map_id"] == state["character"]["map_id"]
                    and tip["quest"] in needs
                    and tip["until"] > time.time()
                    and tip["probes"] < 6
                ):
                    offer("explore_for", dict(target=target, quest=tip["quest"]), "sighted")
        sources = {}
        reward_visible = state.get("minimap_turn_ins") or any(
            u.get("quest_marker") in ("yellow_question_mark", "blue_question_mark")
            for u in state["nearby"]
        )
        for quest, rows in needs.items():
            if quest in self.blocked_rewards:
                continue
            for req in rows:
                if req["kind"] == "item":
                    entry = req["entry"]
                    if source := self.sources.get(entry):
                        sources.setdefault(source.casefold(), set()).add(quest)
                        offer("explore_for", dict(target=source, quest=quest), "sighted")
                    else:
                        self.blockers.append(
                            dict(reason="unverified_item_source", quest=quest, item=entry)
                        )
                        tip = self.advice and self.advice.leads.get((quest, entry))
                        if tip and tip.until > time.time():
                            sources.setdefault(tip.source.casefold(), set()).add(quest)
                            if tip.probes < 6:
                                offer(
                                    "explore_for",
                                    dict(target=tip.source, quest=quest),
                                    "sighted",
                                )
                    if entry and entry in selectors.get("buy", ("", ()))[1]:
                        offer("buy", dict(item=entry), "bought")
                elif req["kind"] == "kill":
                    if not any(
                        u.get("alive")
                        and u.get("type") == "creature"
                        and u.get("entry") == req["entry"]
                        for u in state["nearby"]
                    ):
                        self.blockers.append(
                            dict(
                                reason="missing_target",
                                quest=quest,
                                entry=req["entry"],
                                target=req["name"] or req["entry"],
                            )
                        )
                elif req["kind"] == "interact":
                    self.blockers.append(
                        dict(
                            reason="interaction_required",
                            quest=quest,
                            entry=req["entry"],
                            target=req["name"] or req["entry"],
                        )
                    )
            complete = state["quest_log"][quest].get("complete")
            if not rows and not (complete and reward_visible):
                self.blockers.append(
                    dict(
                        reason="recipient_unseen" if complete else "objective_unverified",
                        quest=quest,
                        target=None,
                    )
                )

        for unit in state["nearby"]:
            name = unit.get("name")
            if not name:
                continue
            args = dict(target=unit["guid"])
            if is_loot_target(unit):
                if not full:
                    offer("loot", args, "looted")
                continue
            if (
                unit.get("type") != "creature"
                or not unit.get("alive")
                or combat_target_blocker(unit)
                or unit.get("claim") == "other"
            ):
                continue
            for quest in sources.get(name.casefold(), ()):
                offer("fight", args, "defeated", quest=quest)

    def selected(self, action, state):
        if not action:
            self.blockers.append(dict(reason="no_viable_plan"))
            return
        if action.skill == "open_trainer":
            self.trainers.add((action.inputs["target"], state["character"].get("level")))
        self.trace.append(action.skill)
