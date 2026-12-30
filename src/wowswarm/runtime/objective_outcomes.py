"""Attribute counter changes and drop opportunities to the observed source."""

import math

from .prediction import PRIVATE_LIMIT, Example, target_unit


def remaining(info, status):
    if status.get("complete") or status.get("failed"):
        return
    for row in info.get("objectives") or ():
        for kind, count, current, ident, name in (
            ("kill", "kill_count", "server_count", "creature_id", "target_name"),
            ("item", "required_item_count", "inventory_count", "required_item_id", "item_name"),
            ("interact", "gameobject_count", "server_count", "gameobject_id", "target_name"),
        ):
            need = (row.get(count) or 0) - (row.get(current) or 0)
            if need > 0:
                yield dict(kind=kind, entry=row.get(ident), name=row.get(name), left=need)


def outstanding(state):
    for quest, status in state.get("quest_log", {}).items():
        for row in remaining(state.get("quests", {}).get(quest, {}), status):
            if row["kind"] in ("item", "kill") and row["entry"]:
                yield quest, row["kind"], row["entry"]


def source_key(unit):
    # Different spawns of the same creature share evidence. Never use GUID
    # proximity or a fuzzy name to attribute a receipt.
    return str(unit.get("entry") or unit["name"].casefold())


class ObjectiveReceipts:
    def __init__(self):
        self.corpses = {}

    def observe(self, action, target, before, after, events):
        if (
            action not in ("skill:fight", "skill:loot")
            or before.get("journal_id") != after.get("journal_id")
            or any(e["kind"] == "disconnected" for e in events)
        ):
            return
        unit = target_unit(before, target)
        if not unit or not unit.get("name") or not str(unit.get("guid")).startswith("0x"):
            return
        try:
            guid = int(unit["guid"], 16)
        except ValueError:
            return
        key = before["journal_id"], guid
        source = source_key(unit)
        pending = {
            (q, k, i)
            for q, k, i in outstanding(before)
            if q in after.get("quest_log", {}) and not after["quest_log"][q].get("failed")
        }
        if action == "skill:fight":
            self.corpses.pop(key, None)
            credit = {
                (e["quest_id"], e["creature_id"])
                for e in events
                if e["kind"] == "quest_kill"
                and e.get("guid") == guid
                and e.get("creature_id")
                and e.get("quest_id")
            }
            earned = any(
                e["kind"] == "xp_gained" and e.get("exp_type") == "kill" and e.get("target") == guid
                for e in events
            )
            if not (earned or credit):
                return  # interrupted, tagged by another player or otherwise unverified
            items = {(q, k, i) for q, k, i in pending if k == "item"}
            if items:
                self.corpses[key] = source, items
                if len(self.corpses) > PRIVATE_LIMIT:
                    del self.corpses[next(iter(self.corpses))]
            for q, k, i in pending:
                if k == "kill":
                    yield Example(
                        "quest:kill",
                        {},
                        {"progress": int((q, i) in credit)},
                        category=f"{q}:{i}:{source}",
                    )
        else:
            window = next(
                (
                    e
                    for e in events
                    if e["kind"] == "loot_opened"
                    and e.get("event_source") == "SMSG_LOOT_RESPONSE"
                    and e.get("guid") == guid
                    and "items" in e
                ),
                None,
            )
            if window is None:
                return
            original, items = self.corpses.pop(key, (None, set()))
            if original != source:
                return
            offered = {row["item"] for row in window["items"]}
            for q, _, i in pending & items:
                yield Example(
                    "quest:item", {}, {"progress": int(i in offered)}, category=f"{q}:{i}:{source}"
                )


def predictions(model, objectives, unit):
    for quest, kind, entry in objectives:
        key = f"{quest}:{entry}:{source_key(unit)}"
        est = model.predict("quest:" + kind, {}, category=key)
        yield dict(
            quest=quest,
            kind=kind,
            entry=entry,
            trials=int(est.support.get("progress", 0)),
            rate=est.mean.get("progress"),
        )


def reward_inputs(info, level):
    # The pre-turn-in money field is observable, but it is not an XP amount.
    qlevel = info.get("quest_level")
    if not level or not qlevel or qlevel < 0:
        return {}
    inputs = dict(quest_level=qlevel, quest_delta=qlevel - level)
    if info.get("max_level_money_reward") is not None:
        inputs["max_level_money_reward"] = info["max_level_money_reward"]
    return inputs


def quest_inputs(state, quest, seconds):
    status = state["quest_log"][quest]
    info = state.get("quests", {}).get(quest, {})
    return dict(
        **reward_inputs(info, state["character"].get("level")),
        ready=int(bool(status.get("complete"))),
        remaining_units=sum(row["left"] for row in remaining(info, status)),
        log_effort=math.log1p(seconds),
    )


def quest_forecast(model, state, quest, skill):
    seconds = model.quest_seconds.get(quest, 0)
    inputs = quest_inputs(state, quest, seconds)
    estimate = model.predict("quest:attempt:" + skill, inputs)
    reward = reward_inputs(state.get("quests", {}).get(quest, {}), state["character"].get("level"))
    xp = model.predict("quest:reward", reward).adjusted("xp") if reward else None
    credit = estimate.adjusted("credit")
    # Attribute a fraction of the eventual payout to one verified advance.
    # Unknown drop sources are still explored independently by the starter.
    return dict(
        quest=quest,
        active_seconds=round(seconds, 2),
        level_delta=inputs.get("quest_delta"),
        reward_xp=xp,
        credit=credit,
        expected_xp=(xp or 0) * credit / max(1, inputs["remaining_units"]),
    )


def quest_trials(model, db, before, after, events, skill, quests, duration):
    """One clock per active quest. Charge only the dispatched top-level skill."""
    active = after.get("quest_log", {})
    prior = before.get("quest_log", {})
    advanced = set()
    for event in events:
        q = event.get("quest_id")
        if q is None:
            continue
        if event["kind"] in (
            "quest_accepted",
            "quest_kill",
            "quest_item",
            "quest_complete",
            "quest_rewarded",
        ):
            advanced.add(q)
        if event["kind"] == "quest_rewarded" and event.get("experience_reward") is not None:
            inputs = reward_inputs(
                before.get("quests", {}).get(q, {}), before["character"].get("level")
            )
            if inputs:
                yield Example("quest:reward", inputs, {"xp": event["experience_reward"]})
    for q in quests:
        if q not in prior:
            continue
        elapsed = model.quest_seconds.get(q, 0)
        inputs = quest_inputs(before, q, elapsed)
        if q in active:
            final = quest_inputs(after, q, elapsed)
            if final["ready"] > inputs["ready"] or (
                final["remaining_units"] < inputs["remaining_units"]
                and after.get("quests", {}).get(q, {}).get("objectives")
                and not active[q].get("failed")
            ):
                advanced.add(q)
        elif q not in advanced:
            continue
        yield Example("quest:attempt:" + skill, inputs, {"credit": int(q in advanced)})
        if q not in advanced:
            model.quest_seconds[q] = elapsed + duration
            db.execute("INSERT OR REPLACE INTO quest_effort VALUES (?,?)", (q, elapsed + duration))
    for q in set(model.quest_seconds) & (advanced | (prior.keys() - active.keys())):
        del model.quest_seconds[q]
        db.execute("DELETE FROM quest_effort WHERE quest=?", (q,))
