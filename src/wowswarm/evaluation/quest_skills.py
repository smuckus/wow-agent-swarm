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
        self._searches: dict[str, dict] = {}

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
            if unit["distance"] <= 4:
                return SkillResult(
                    "needs_replan",
                    f"already within 4 yards of {target}; choose an interaction or objective skill",
                )
            return await self._approach(ctx, unit)
        known = self.sightings.get(target.casefold())
        if not known or known["map_id"] != snapshot["character"]["map_id"]:
            return SkillResult("needs_replan", "target has no observed position on this map")
        moved = await ctx.action("move_to", *coordinates(known["position"]), max_yards=150.0)
        return SkillResult(
            "done" if moved["result"] in {"arrived", "partial"} else "needs_replan",
            moved.get("reason") or moved["result"],
        )

    async def search(self, ctx) -> SkillResult:
        target_text = ctx.inputs["target"]
        snapshot = ctx.snapshot(radius=RADIUS)
        if unit := visible(snapshot, target_text):
            return await self._approach(ctx, unit)
        key = target_text.casefold()
        search = self._searches.get(key)
        if search is None:
            character = snapshot["character"]
            search = {
                "center": coordinates(character["position"]),
                "index": 0,
            }
            self._searches[key] = search
        center = search["center"]
        waypoints = ((40, 0), (40, -90), (40, 180), (40, 90)) + tuple(
            (90, angle) for angle in (0, -45, -90, -135, 180, 135, 90, 45)
        )
        end = min(search["index"] + 3, len(waypoints))
        for radius, angle in waypoints[search["index"] : end]:
            radians = math.radians(angle)
            result = await ctx.action(
                "move_to",
                center[0] + radius * math.cos(radians),
                center[1] + radius * math.sin(radians),
                center[2],
            )
            snapshot = ctx.snapshot(radius=RADIUS)
            if unit := visible(snapshot, target_text):
                self._searches.pop(key, None)
                moved = await self._approach(ctx, unit)
                return (
                    moved if moved.status != "done" else SkillResult("done", f"found {target_text}")
                )
            if result.get("result") not in {"arrived", "partial"}:
                continue
        search["index"] = end
        if end >= len(waypoints):
            self._searches.pop(key, None)
            return SkillResult(
                "needs_replan",
                f"{target_text} was not seen after searching around the area",
            )
        return SkillResult(
            "progress",
            f"searched {end}/{len(waypoints)} waypoints for {target_text}",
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

    async def fight(self, ctx) -> SkillResult:
        target = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"])
        if target is None or not target["alive"]:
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

    async def equip(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot()
        equipped = {row["guid"] for row in snapshot["equipment"] if row}
        candidates = [
            row
            for row in snapshot["inventory"]
            if row["entry"] == ctx.inputs["item"] and row["guid"] not in equipped
        ]
        if not candidates:
            return SkillResult("needs_replan", "no carried copy of that item is unequipped")
        item = max(
            candidates,
            key=lambda row: (
                int(row.get("item_level", 0)),
                int(row.get("required_level", 0)),
            ),
        )
        return action_result(
            await ctx.action("equip_item", int(item["guid"], 16)),
            "equipped",
        )

    async def use(self, ctx) -> SkillResult:
        item = next(
            (row for row in ctx.snapshot()["inventory"] if row["entry"] == ctx.inputs["item"]),
            None,
        )
        if item is None:
            return SkillResult("needs_replan", "that item is not in the carried inventory")
        result = await ctx.action("use_item", int(item["guid"], 16))
        if result["result"] in {"started", "launched"}:
            return SkillResult("done", result["result"])
        return action_result(result, "started")

    async def train(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        unit = visible(snapshot, ctx.inputs["target"])
        if unit is None:
            return SkillResult("needs_replan", "trainer is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        guid = int(unit["guid"], 16)
        screen = await ctx.action("list_trainer", guid)
        if screen["result"] != "opened":
            return action_result(screen, "opened")
        money = int(snapshot["character"].get("money") or 0)
        offers = sorted(
            (
                offer
                for offer in screen.get("offers", [])
                if offer.get("state") == "available" and int(offer.get("price") or 0) <= money
            ),
            key=lambda offer: (
                int(offer.get("price") or 0),
                int(offer.get("required_level") or 0),
                int(offer.get("offer") or 0),
            ),
        )
        if not offers:
            return SkillResult("needs_replan", "no affordable available trainer offer")
        offer = offers[0]
        return action_result(
            await ctx.action("train_spell", guid, offer["offer"]),
            "trained",
        )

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
