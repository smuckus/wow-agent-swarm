"""Player-equivalent local mechanics for the single-agent quest benchmark."""

import asyncio
import math

from wowswarm.runtime import SkillResult

RADIUS = 130.0
HEADINGS = {"N": 0, "NE": -45, "E": -90, "SE": -135, "S": 180, "SW": 135, "W": 90, "NW": 45}


def coordinates(position: dict) -> tuple[float, float, float]:
    return position["x"], position["y"], position["z"]


def matches(snapshot: dict, name: str) -> list[dict]:
    key = name.casefold()
    return sorted(
        (
            unit
            for unit in snapshot["nearby"]
            if key in ((unit.get("name") or "").casefold(), unit["guid"].casefold())
        ),
        key=lambda unit: unit.get("distance", float("inf")),
    )


def visible(snapshot: dict, name: str, *, alive: bool | None = None) -> dict | None:
    return next(
        (
            unit
            for unit in matches(snapshot, name)
            if alive is None or unit.get("alive", True) == alive
        ),
        None,
    )


def action_result(result: dict, expected: str) -> SkillResult:
    reason = result.get("reason") or result.get("kind") or result["result"]
    return SkillResult("done" if result["result"] == expected else "needs_replan", reason)


class QuestSkills:
    def __init__(self, sightings: dict) -> None:
        self.sightings = sightings
        self._search_key: tuple[int, str] | None = None
        self._search_center: tuple[float, float, float] | None = None
        self._search_index = 0

    @staticmethod
    async def _approach(ctx, unit: dict, distance: float = 4) -> SkillResult:
        guid = unit["guid"]
        alive = unit.get("alive")
        for _ in range(3):
            if unit["distance"] <= distance:
                return SkillResult("done")
            if not unit.get("position"):
                return SkillResult("needs_replan", "target has no observed position")
            movement = await ctx.action("move_to", *coordinates(unit["position"]))
            if movement["result"] not in {"arrived", "partial"}:
                return action_result(movement, "arrived")
            unit = visible(ctx.snapshot(radius=RADIUS), guid, alive=alive)
            if unit is None:
                return SkillResult("needs_replan", "target left observation range or changed state")
        if unit["distance"] <= distance:
            return SkillResult("done")
        return SkillResult("progress", f"target is still {unit['distance']:.1f} yards away")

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
        if unit := visible(snapshot, target, alive=True):
            return await self._approach(ctx, unit)
        key = target.casefold()
        known = self.sightings.get(key)
        if not known or known["map_id"] != snapshot["character"]["map_id"]:
            return SkillResult("needs_replan", "target has no observed position on this map")
        moved = await ctx.action("move_to", *coordinates(known["position"]), max_yards=150.0)
        if moved["result"] == "partial":
            return SkillResult("progress", moved.get("reason") or f"moving toward {target}")
        if moved["result"] != "arrived":
            return action_result(moved, "arrived")
        if unit := visible(ctx.snapshot(radius=RADIUS), target, alive=True):
            return await self._approach(ctx, unit)
        self.sightings.pop(key, None)
        return SkillResult(
            "needs_replan", f"{target} was not visible at its last observed position"
        )

    async def search(self, ctx) -> SkillResult:
        target = ctx.inputs["target"]
        snapshot = ctx.snapshot(radius=RADIUS)
        if unit := visible(snapshot, target, alive=True):
            self._search_key = None
            return await self._approach(ctx, unit)
        character = snapshot["character"]
        if not character or not character["position"]:
            return SkillResult("needs_replan", "search origin is unavailable")
        key = (character["map_id"], target.casefold())
        if key != self._search_key:
            self._search_key = key
            self._search_center = coordinates(character["position"])
            self._search_index = 0
        assert self._search_center is not None
        x, y, z = self._search_center
        waypoints = tuple((radius, angle) for radius in (40, 90) for angle in (0, -90, 180, 90))
        end = min(self._search_index + 3, len(waypoints))
        while self._search_index < end:
            radius, angle = waypoints[self._search_index]
            radians = math.radians(angle)
            await ctx.action(
                "move_to", x + radius * math.cos(radians), y + radius * math.sin(radians), z
            )
            self._search_index += 1
            snapshot = ctx.snapshot(radius=RADIUS)
            if (snapshot["character"] or {}).get("map_id") != key[0]:
                self._search_key = None
                return SkillResult("needs_replan", "map changed during search")
            if unit := visible(snapshot, target, alive=True):
                self._search_key = None
                return await self._approach(ctx, unit)
        if end == len(waypoints):
            self._search_key = None
            return SkillResult(
                "needs_replan", f"{target} was not seen after searching {end} waypoints"
            )
        return SkillResult("progress", f"searched {end}/{len(waypoints)} waypoints for {target}")

    async def travel(self, ctx) -> SkillResult:
        result = await ctx.action("travel_to", ctx.inputs["destination"])
        return action_result(result, "arrived")

    async def talk(self, ctx) -> SkillResult:
        unit = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"], alive=True)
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

    async def fight(self, ctx) -> SkillResult:
        target = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"], alive=True)
        if target is None:
            return SkillResult("needs_replan", "living fight target is not visible")
        guid = int(target["guid"], 16)
        spell = ctx.inputs.get("spell")
        if spell is not None and not any(
            entry["id"] == spell for entry in ctx.snapshot()["spellbook"]
        ):
            return SkillResult("needs_replan", "requested spell is not in the spellbook")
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
        target = ctx.inputs["target"]
        item = ctx.inputs.get("item")
        candidates = [
            unit
            for unit in matches(ctx.snapshot(radius=RADIUS), target)
            if (
                unit.get("gameobject_type") == 3
                if unit.get("type") == "gameobject"
                else unit.get("alive") is False and unit.get("lootable", True)
            )
        ]
        if not candidates:
            return SkillResult("needs_replan", "no matching corpse or container is visible")
        last_reason = "matching loot is empty or unavailable"
        for unit in candidates[:3]:
            distance = 2 if unit.get("type") == "gameobject" else 4
            moved = await self._approach(ctx, unit, distance)
            if moved.status != "done":
                return moved
            opened = await ctx.action("loot", int(unit["guid"], 16))
            if opened["result"] != "opened":
                if opened.get("reason") in {"chest_in_use", "not_visible", "server_released"}:
                    last_reason = opened["reason"]
                    continue
                return action_result(opened, "opened")
            try:
                if item is not None:
                    slot = next(
                        (row["slot"] for row in opened["items"] if row["item"] == item), None
                    )
                    if slot is None:
                        last_reason = f"item {item} was not found in matching loot windows"
                        continue
                    return action_result(await ctx.action("loot_item", slot), "stored")
                if not (opened["items"] or opened.get("gold")):
                    continue
                stored = 0
                for row in opened["items"]:
                    result = await ctx.action("loot_item", row["slot"])
                    if result["result"] != "stored":
                        if stored:
                            reason = result.get("reason") or result["result"]
                            return SkillResult("progress", f"stored {stored} loot slots; {reason}")
                        return action_result(result, "stored")
                    stored += 1
                if opened.get("gold"):
                    coins = await ctx.action("loot_money")
                    if coins["result"] != "collected" and stored:
                        return SkillResult(
                            "progress",
                            f"stored {stored} loot slots; {coins.get('reason') or coins['result']}",
                        )
                    return action_result(coins, "collected")
                return SkillResult("done", f"stored {stored} loot slots")
            finally:
                await ctx.action("release_loot")
        return SkillResult("needs_replan", last_reason)

    async def use(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        item = next(
            (item for item in snapshot["inventory"] if item["entry"] == ctx.inputs["item"]),
            None,
        )
        if item is None:
            return SkillResult("needs_replan", "that item is not in the carried inventory")
        target_name = ctx.inputs.get("target")
        target = None
        if target_name is not None:
            target = visible(snapshot, target_name)
            if target is None:
                return SkillResult("needs_replan", "item target is not visible")
        result = await ctx.action(
            "use_item", int(item["guid"], 16), int(target["guid"], 16) if target else None
        )
        if result["result"] in {"started", "launched"}:
            return SkillResult("done", result["result"])
        return action_result(result, "started")

    async def turn_in(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        quest = ctx.inputs["quest"]
        unit = visible(snapshot, ctx.inputs["target"], alive=True)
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
