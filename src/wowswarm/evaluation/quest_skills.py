"""Player-equivalent local mechanics for the single-agent quest benchmark."""

import asyncio
import math

from wowswarm.runtime import SkillResult

RADIUS = 130.0
HEADINGS = {"N": 0, "NE": -45, "E": -90, "SE": -135, "S": 180, "SW": 135, "W": 90, "NW": 45}


def coordinates(position: dict) -> tuple[float, float, float]:
    return position["x"], position["y"], position["z"]


def visible(snapshot: dict, name: str) -> dict | None:
    return next(
        (
            unit
            for unit in snapshot["nearby"]
            if name.casefold() in (unit.get("name", "").casefold(), unit["guid"].casefold())
        ),
        None,
    )


def action_result(result: dict, expected: str) -> SkillResult:
    reason = result.get("reason") or result.get("kind") or result["result"]
    return SkillResult("done" if result["result"] == expected else "needs_replan", reason)


class QuestSkills:
    def __init__(self, sightings: dict) -> None:
        self.sightings = sightings

    @staticmethod
    async def _approach(ctx, unit: dict, distance: float = 4) -> SkillResult:
        if unit["distance"] <= distance:
            return SkillResult("done")
        return action_result(await ctx.action("move_to", *coordinates(unit["position"])), "arrived")

    async def scout(self, ctx) -> SkillResult:
        current = ctx.snapshot()["character"]
        x, y, z = coordinates(current["position"])
        angle = math.radians(HEADINGS[ctx.inputs["heading"]])
        distance = ctx.inputs["yards"]
        result = await ctx.action(
            "move_to", x + distance * math.cos(angle), y + distance * math.sin(angle), z
        )
        return SkillResult(
            "done" if result["result"] in {"arrived", "partial"} else "needs_replan",
            result.get("reason") or result["result"],
        )

    async def goto(self, ctx) -> SkillResult:
        target = ctx.inputs["target"]
        snapshot = ctx.snapshot(radius=RADIUS)
        if unit := visible(snapshot, target):
            return await self._approach(ctx, unit)
        known = self.sightings.get(target.casefold())
        if not known or known["map_id"] != snapshot["character"]["map_id"]:
            return SkillResult("needs_replan", "target has no observed position on this map")
        moved = await ctx.action("move_to", *coordinates(known["position"]), max_yards=150.0)
        return SkillResult(
            "done" if moved["result"] in {"arrived", "partial"} else "needs_replan",
            moved.get("reason") or moved["result"],
        )

    async def talk(self, ctx) -> SkillResult:
        unit = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"])
        if unit is None:
            return SkillResult("needs_replan", "talk target is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        return action_result(await ctx.action("talk_to", int(unit["guid"], 16)), "opened")

    async def accept(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot()
        dialog = snapshot["dialog"]
        if not dialog:
            return SkillResult("needs_replan", "open the giver's quest dialog before accepting")
        return action_result(
            await ctx.action("accept_quest", dialog["guid"], ctx.inputs["quest"]), "accepted"
        )

    async def read(self, ctx) -> SkillResult:
        return action_result(await ctx.action("quest_info", ctx.inputs["quest"]), "read")

    @staticmethod
    async def _fight_at_range(ctx, guid: str, spell: dict) -> SkillResult | None:
        """Keep casting from range until the target closes or the pull ends."""
        low = spell["min_range_yards"]
        high = spell["max_range_yards"]
        standoff = max(low + 0.5, high - 4.0)
        range_retry = False
        moves = 0
        try:
            async with asyncio.timeout(45):
                while True:
                    snapshot = ctx.snapshot(radius=RADIUS)
                    character = snapshot.get("character") or {}
                    if not character.get("alive"):
                        return SkillResult("needs_replan", "character died in combat")
                    target = visible(snapshot, guid)
                    if target is None:
                        return SkillResult("needs_replan", "fight target left observation range")
                    if not target.get("alive"):
                        return SkillResult("done", f"defeated {target.get('name') or guid}")
                    distance = target["distance"]
                    if distance <= 4.0:
                        return None
                    if distance < low:
                        return SkillResult(
                            "needs_replan", "target is inside the spell's minimum range"
                        )

                    if distance > standoff + 0.5:
                        if moves >= 3 or not (character.get("position") and target.get("position")):
                            return SkillResult(
                                "needs_replan", "could not reach observed spell range"
                            )
                        origin = coordinates(character["position"])
                        destination = coordinates(target["position"])
                        length = math.dist(origin, destination)
                        if length <= standoff:
                            return SkillResult(
                                "needs_replan", "target distance changed during approach"
                            )
                        fraction = 1 - standoff / length
                        point = tuple(
                            start + (end - start) * fraction
                            for start, end in zip(origin, destination, strict=True)
                        )
                        movement = await ctx.action("move_to", *point)
                        if movement["result"] not in {"arrived", "partial"}:
                            return action_result(movement, "arrived")
                        moves += 1
                        continue

                    current_spell = next(
                        (row for row in snapshot["spellbook"] if row["id"] == spell["id"]),
                        None,
                    )
                    if current_spell is None:
                        return SkillResult("needs_replan", "ranged spell is unavailable")
                    if current_spell.get("ready"):
                        await ctx.action("face", int(guid, 16))
                        cast = await ctx.action("cast", spell["id"], int(guid, 16))
                        if cast["result"] != "launched":
                            if cast.get("reason") == "out_of_range" and not range_retry:
                                range_retry = True
                                standoff = max(low + 0.5, standoff - 4.0)
                                continue
                            return action_result(cast, "launched")
                    await asyncio.sleep(0.3)
        except TimeoutError:
            return SkillResult("needs_replan", "ranged fight timed out")

    async def fight(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        target = visible(snapshot, ctx.inputs["target"])
        if target is None or not target.get("alive"):
            return SkillResult("needs_replan", "living fight target is not visible")
        guid = int(target["guid"], 16)
        spell = ctx.inputs.get("spell")
        spellbook = snapshot["spellbook"]
        if spell is not None and not any(entry["id"] == spell for entry in spellbook):
            return SkillResult("needs_replan", "requested spell is not in the spellbook")
        ranged = next(
            (
                entry
                for entry in spellbook
                if entry.get("ready")
                and entry.get("max_range_yards", 0) > 8
                and (entry["id"] == spell if spell is not None else entry.get("direct_damage"))
                and target["distance"] >= entry["min_range_yards"]
            ),
            None,
        )
        if ranged is not None:
            result = await self._fight_at_range(ctx, target["guid"], ranged)
            if result is not None:
                return result
            target = visible(ctx.snapshot(radius=RADIUS), target["guid"])
            if target is None or not target.get("alive"):
                return SkillResult("needs_replan", "fight target disappeared before melee")
            spell = ranged["id"]
        moved = await self._approach(ctx, target, distance=3)
        if moved.status != "done":
            return moved
        await ctx.action("face", guid)
        attack = await ctx.action("attack", guid)
        if attack["result"] != "started":
            return action_result(attack, "started")
        async with asyncio.timeout(45):
            while True:
                snapshot = ctx.snapshot()
                unit = visible(snapshot, target["guid"])
                if not snapshot["character"]["alive"]:
                    return SkillResult("needs_replan", "character died in combat")
                if unit is None:
                    return SkillResult("needs_replan", "fight target left observation range")
                if not unit["alive"]:
                    return SkillResult("done", f"defeated {target.get('name', target['guid'])}")
                if unit["distance"] > 4:
                    moved = await self._approach(ctx, unit, distance=3)
                    if moved.status != "done":
                        return moved
                await ctx.action("face", guid)
                if spell is not None and any(
                    entry["id"] == spell and entry["ready"] for entry in snapshot["spellbook"]
                ):
                    await ctx.action("cast", spell, guid)
                await asyncio.sleep(0.3)

    async def loot(self, ctx) -> SkillResult:
        corpse = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"])
        if corpse is None or corpse["alive"]:
            return SkillResult("needs_replan", "loot target is not an observed corpse")
        moved = await self._approach(ctx, corpse)
        if moved.status != "done":
            return moved
        result = await ctx.action("loot", int(corpse["guid"], 16))
        if result["result"] != "opened":
            return action_result(result, "opened")
        try:
            item = ctx.inputs["item"]
            slot = next((row["slot"] for row in result["items"] if row["item"] == item), None)
            if slot is None:
                return SkillResult("needs_replan", f"item {item} is not in the loot window")
            return action_result(await ctx.action("loot_item", slot), "stored")
        finally:
            await ctx.action("release_loot")

    async def turn_in(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        quest = ctx.inputs["quest"]
        unit = visible(snapshot, ctx.inputs["target"])
        if unit is None:
            return SkillResult("needs_replan", "reward giver is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        guid = int(unit["guid"], 16)
        dialog = snapshot["dialog"] or {}
        if (
            dialog.get("kind") == "offer_reward"
            and dialog.get("guid") == guid
            and dialog.get("quest_id") == quest
        ):
            offered = dialog
        else:
            offered = await ctx.action("complete_quest", guid, quest)
        if offered.get("kind") != "offer_reward":
            return SkillResult(
                "needs_replan", offered.get("reason") or offered.get("kind") or offered["result"]
            )
        choices = offered.get("choice_item_rewards", [])
        choice = ctx.inputs.get("choice")
        if len(choices) > 1 and choice is None:
            return SkillResult("needs_replan", "choose an observed reward index")
        return action_result(
            await ctx.action("choose_reward", guid, quest, choice or 0), "rewarded"
        )

    async def wait(self, _ctx) -> SkillResult:
        await asyncio.sleep(6)
        return SkillResult("done", "waited for a new observation")
