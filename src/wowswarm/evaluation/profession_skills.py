"""Player-observed trainer, vendor and profession skills for planner evaluations."""

import math
from collections import Counter

from wowswarm.client.professions import TRACKING_RESOURCE_KEYS
from wowswarm.roads import DEFAULT_ROAD_SNAP
from wowswarm.runtime import SkillResult

from .quest_skills import HEADINGS, RADIUS, QuestSkills, action_result, matches

TARGET = {"type": "string", "required": True, "minLength": 1}
ID = {"type": "integer", "required": True, "minimum": 1}
PROFESSION_SKILLS = {
    "open_trainer": {
        "description": "Approach a visible trainer and show the server's offers.",
        "input_schema": {"target": TARGET},
        "expected_effects": ("trainer offers become visible",),
        "tags": ("trainer", "profession"),
    },
    "train": {
        "description": "Learn an available offer from the open trainer by its observed offer ID.",
        "input_schema": {"offer": ID},
        "expected_effects": ("the selected offer is learned",),
        "tags": ("trainer", "profession"),
    },
    "open_vendor": {
        "description": "Approach a visible vendor and show the server's stock and prices.",
        "input_schema": {"target": TARGET},
        "expected_effects": ("vendor stock becomes visible",),
        "tags": ("vendor", "inventory"),
    },
    "buy": {
        "description": "Buy one bundle from the open vendor or a visible vendor with known stock.",
        "input_schema": {"item": ID, "vendor": {**TARGET, "required": False}},
        "expected_effects": ("the selected item enters inventory",),
        "tags": ("vendor", "inventory"),
    },
    "track": {
        "description": "Enable resource tracking for an observed learned gathering skill ID.",
        "input_schema": {"skill_id": ID},
        "expected_effects": ("nearby resource nodes appear in tracking",),
        "tags": ("profession", "gathering"),
    },
    "follow_road": {
        "description": "Follow a locally observed road in a compass direction.",
        "input_schema": {
            "heading": {"type": "string", "required": True, "enum": list(HEADINGS)},
            "yards": {"type": "integer", "required": True, "minimum": 20, "maximum": 150},
        },
        "expected_effects": ("character traverses part of the visible road",),
        "tags": ("movement", "explore"),
    },
    "gather": {
        "description": "Approach a currently tracked resource by name or GUID, gather and loot it.",
        "input_schema": {"target": TARGET},
        "expected_effects": ("loot from the selected node enters inventory",),
        "tags": ("profession", "gathering"),
    },
    "craft": {
        "description": "Craft one instance of an observed recipe ID using carried reagents.",
        "input_schema": {"recipe": ID},
        "expected_effects": ("reagents are consumed and the result enters inventory",),
        "tags": ("profession", "crafting"),
    },
}
PROFESSION_ACTIONS = (
    "list_trainer",
    "train_spell",
    "observe_recipes",
    "list_vendor_stock",
    "buy_item",
    "track",
    "gather",
    "craft",
    "follow_road",
)


class ProfessionSkills(QuestSkills):
    def __init__(self, sightings: dict) -> None:
        super().__init__(sightings)
        self.trainer = None
        self.trainers = {}
        self._rejected_training = {}
        self.vendor = None
        self.vendors = {}
        self.purchases = {}

    @staticmethod
    def _training_state(snapshot):
        return (
            snapshot["character"].get("level"),
            tuple(sorted(spell["id"] for spell in snapshot.get("spellbook", ()))),
            tuple(sorted((row["id"], row["value"], row["max"]) for row in snapshot["professions"])),
        )

    def _affordable_offers(self, trainer, snapshot):
        money = snapshot["character"]["money"]
        state = self._training_state(snapshot)
        return [
            row
            for row in trainer["offers"]
            if row["state"] != "known"
            and row["price"] <= money
            and self._rejected_training.get((trainer["guid"], row["offer"])) != state
        ]

    def _exhausted_trainer(self, guid, snapshot):
        if (trainer := self.trainers.get(guid)) is None:
            return False
        offers = self._affordable_offers(trainer, snapshot)
        return not offers or (
            trainer["training_state"] == self._training_state(snapshot)
            and all(row["state"] != "available" for row in offers)
        )

    def exhausted_local_trainer_targets(self, snapshot):
        """Names and GUIDs whose nearby trainer screen has no usable new offer."""
        return {
            value.casefold()
            for unit in snapshot["nearby"]
            if unit.get("is_trainer")
            and not unit.get("is_vendor")
            and unit["distance"] <= 12
            and self._exhausted_trainer(unit["guid"], snapshot)
            for value in (unit.get("name"), unit["guid"])
            if value
        }

    async def goto(self, ctx):
        if ctx.inputs["target"].casefold() in self.checked_vendor_targets(ctx.snapshot()):
            return SkillResult("needs_replan", "vendor was checked and has no new shopping options")
        if ctx.inputs["target"].casefold() in self.exhausted_local_trainer_targets(
            ctx.snapshot(radius=RADIUS)
        ):
            return SkillResult("needs_replan", "nearby trainer has no affordable new training")
        return await super().goto(ctx)

    async def search(self, ctx):
        if ctx.inputs["target"].casefold() in self.checked_vendor_targets(ctx.snapshot()):
            return SkillResult("needs_replan", "vendor was checked and has no new shopping options")
        if ctx.inputs["target"].casefold() in self.exhausted_local_trainer_targets(
            ctx.snapshot(radius=RADIUS)
        ):
            return SkillResult("needs_replan", "nearby trainer has no affordable new training")
        return await super().search(ctx)

    async def open_trainer(self, ctx):
        unit = self._npc(ctx, "is_trainer")
        if unit is None:
            return SkillResult("needs_replan", "requested trainer is not visible")
        if self._exhausted_trainer(unit["guid"], ctx.snapshot()):
            return SkillResult("needs_replan", "trainer has no affordable new training")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        result = await ctx.action("list_trainer", int(unit["guid"], 16))
        self.trainer = None
        if result["result"] == "opened":
            self.trainer = {
                "target": unit["name"],
                "guid": unit["guid"],
                "training_state": self._training_state(ctx.snapshot()),
                "offers": [
                    {key: row[key] for key in ("offer", "name", "state", "price", "rank")}
                    for row in result["offers"]
                ],
            }
            self.trainers[unit["guid"]] = self.trainer
        return action_result(result, "opened")

    async def train(self, ctx):
        if not self.trainer:
            return SkillResult("needs_replan", "open a trainer first")
        offer = ctx.inputs["offer"]
        snapshot = ctx.snapshot()
        known = next(
            (
                row
                for row in self._affordable_offers(self.trainer, snapshot)
                if row["offer"] == offer and row["state"] == "available"
            ),
            None,
        )
        if known is None:
            return SkillResult("needs_replan", "offer is not available and affordable")
        result = await ctx.action("train_spell", int(self.trainer["guid"], 16), offer)
        if result["result"] == "trained":
            known["state"] = "known"
            await ctx.action("observe_recipes")
        elif result.get("reason") == "not_enough_skill":
            self._rejected_training[self.trainer["guid"], offer] = self._training_state(snapshot)
        return action_result(result, "trained")

    @staticmethod
    def _affordable_stock(vendor, snapshot):
        money = (snapshot.get("character") or {}).get("money", 0)
        return {
            row["entry"]
            for row in vendor["items"]
            if row["price"] <= money and row["available"] != 0
        }

    @staticmethod
    def _needed_reagents(snapshot):
        return {
            row["item"]
            for recipe in snapshot["recipes"]
            for row in recipe.get("missing_reagents", ())
        }

    def _vendor_opportunities(self, vendor, snapshot):
        affordable = self._affordable_stock(vendor, snapshot)
        return affordable, affordable & self._needed_reagents(snapshot)

    def _vendor_has_new_stock_options(self, guid, snapshot):
        vendor = self.vendors.get(guid)
        if vendor is None:
            return True
        affordable, needed = self._vendor_opportunities(vendor, snapshot)
        known_affordable, known_needed = vendor["checked_options"]
        return bool(affordable - known_affordable or needed - known_needed)

    def checked_vendor_targets(self, snapshot):
        """Recognize checked shops that offer no new way to get a missing reagent."""
        return {
            value.casefold()
            for guid, vendor in self.vendors.items()
            if not self._vendor_has_new_stock_options(guid, snapshot)
            and not self._vendor_opportunities(vendor, snapshot)[1]
            for value in (guid, vendor["target"])
            if value
        }

    async def _read_vendor(self, ctx, unit):
        result = await ctx.action("list_vendor_stock", int(unit["guid"], 16))
        self.vendor = None
        if result["result"] == "opened":
            self.vendor = {
                "target": unit["name"],
                "guid": unit["guid"],
                "items": [
                    {
                        key: row[key]
                        for key in ("entry", "name", "price", "bundle_size", "available")
                    }
                    for row in result["items"]
                ],
            }
            snapshot = ctx.snapshot()
            self.vendor["checked_options"] = self._vendor_opportunities(self.vendor, snapshot)
            self.vendor["observed_sequence"] = snapshot.get("event_sequence")
            self.vendors[unit["guid"]] = self.vendor
        return result

    async def open_vendor(self, ctx):
        unit = self._npc(ctx, "is_vendor")
        if unit is None:
            return SkillResult("needs_replan", "requested vendor is not visible")
        if not self._vendor_has_new_stock_options(unit["guid"], ctx.snapshot()):
            return SkillResult(
                "needs_replan", "vendor stock was already checked with the same shopping options"
            )
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        return action_result(await self._read_vendor(ctx, unit), "opened")

    async def buy(self, ctx):
        item = ctx.inputs["item"]
        vendor = self.vendor
        if target := ctx.inputs.get("vendor"):
            unit = self._npc(ctx, "is_vendor", target)
            vendor = self.vendors.get(unit["guid"]) if unit else None
            if not vendor or item not in self._affordable_stock(vendor, ctx.snapshot()):
                return SkillResult(
                    "needs_replan", "item is not affordable in the vendor's known stock"
                )
            moved = await self._approach(ctx, unit)
            if moved.status != "done":
                return moved
            if vendor is not self.vendor:
                opened = await self._read_vendor(ctx, unit)
                if opened["result"] != "opened":
                    return action_result(opened, "opened")
                vendor = self.vendor
        if not vendor or item not in self._affordable_stock(vendor, ctx.snapshot()):
            return SkillResult("needs_replan", "item is not affordable in the open vendor's stock")
        result = await ctx.action("buy_item", int(vendor["guid"], 16), item)
        if result["result"] == "bought":
            stock = next(row for row in vendor["items"] if row["entry"] == item)
            stock["available"] = result["available"]
            key = vendor["guid"], item
            previous = self.purchases.pop(key, None)
            self.purchases[key] = {
                "vendor": vendor["target"],
                "name": stock["name"],
                "item": item,
                "quantity_bought": result["count"]
                + (previous["quantity_bought"] if previous else 0),
            }
        return action_result(result, "bought")

    @staticmethod
    def _npc(ctx, flag, target=None):
        return next(
            (
                unit
                for unit in matches(ctx.snapshot(radius=RADIUS), target or ctx.inputs["target"])
                if unit.get(flag) and unit.get("alive")
            ),
            None,
        )

    async def track(self, ctx):
        return action_result(await ctx.action("track", ctx.inputs["skill_id"]), "tracking")

    async def craft(self, ctx):
        return action_result(await ctx.action("craft", ctx.inputs["recipe"]), "crafted")

    async def follow_road(self, ctx):
        heading = math.radians(HEADINGS[ctx.inputs["heading"]])
        result = await ctx.action("follow_road", heading, max_yards=ctx.inputs["yards"])
        if result["result"] in {"arrived", "partial"} and result.get("road_distance", 0) > 0:
            return SkillResult("done", f"followed the road for {result['road_distance']:g} yards")
        return SkillResult("needs_replan", result.get("reason") or "road movement made no progress")

    @staticmethod
    def _road_headings(snapshot):
        roads = snapshot.get("roads", {})
        road = roads.get("nearest")
        distance = roads.get("distance")
        if not road or distance is None or distance > DEFAULT_ROAD_SNAP:
            return []
        return list(
            dict.fromkeys(
                min(
                    HEADINGS,
                    key=lambda label: abs(
                        math.remainder(road[key] - math.radians(HEADINGS[label]), math.tau)
                    ),
                )
                for key in ("bearing_to_start", "bearing_to_end")
            )
        )

    @staticmethod
    def tracked_node(snapshot, target, event=None):
        character = snapshot["character"]
        if not character or character["in_combat"]:
            return None
        target = target.casefold()
        guid = (
            event.data.get("guid")
            if event is not None and event.data.get("type") == "gameobject"
            else None
        )
        return next(
            (
                row
                for row in snapshot["tracked_nodes"]
                if target in (row["guid"].casefold(), (row.get("name") or "").casefold())
                and (guid is None or row["guid"] == guid)
            ),
            None,
        )

    async def gather(self, ctx):
        return await self._gather_node(
            ctx, self.tracked_node(ctx.snapshot(radius=RADIUS), ctx.inputs["target"], ctx.cause)
        )

    async def _gather_node(self, ctx, node):
        if node is None:
            return SkillResult("needs_replan", "requested resource is not currently tracked")
        moved = await self._approach(ctx, node, distance=2)
        if moved.status != "done":
            return moved
        guid = node["guid"]
        for _ in range(3):
            if self.tracked_node(ctx.snapshot(radius=RADIUS), guid) is None:
                return SkillResult("needs_replan", "resource is no longer tracked")
            result = await ctx.action("gather", int(guid, 16))
            if result.get("reason") != "try_again":
                break
        if result["result"] != "opened":
            return action_result(result, "opened")
        try:
            if not result["items"]:
                return SkillResult("needs_replan", "gathered node held no loot")
            for item in result["items"]:
                stored = await ctx.action("loot_item", item["slot"])
                if stored["result"] != "stored":
                    return action_result(stored, "stored")
            return SkillResult("done", f"gathered and looted {node['name']}")
        finally:
            await ctx.action("release_loot")

    def observed_inputs(self, snapshot):
        nearby = {unit["guid"] for unit in snapshot["nearby"] if unit["distance"] <= 6}
        trainer = self.trainer if self.trainer and self.trainer["guid"] in nearby else None
        visible_vendors = {unit["guid"] for unit in snapshot["nearby"] if unit.get("is_vendor")}
        return {
            "open_trainer": (
                "target",
                list(
                    dict.fromkeys(
                        unit["name"]
                        for unit in snapshot["nearby"]
                        if unit.get("is_trainer")
                        and unit.get("name")
                        and (trainer is None or unit["guid"] != trainer["guid"])
                        and not self._exhausted_trainer(unit["guid"], snapshot)
                    )
                )[:12],
            ),
            "open_vendor": (
                "target",
                list(
                    dict.fromkeys(
                        unit["name"]
                        for unit in snapshot["nearby"]
                        if unit.get("is_vendor")
                        and unit.get("name")
                        and self._vendor_has_new_stock_options(unit["guid"], snapshot)
                    )
                )[:12],
            ),
            "train": (
                "offer",
                [
                    row["offer"]
                    for row in self._affordable_offers(trainer, snapshot)
                    if row["state"] == "available"
                ]
                if trainer
                else [],
            ),
            "buy": (
                "item",
                sorted(
                    {
                        item
                        for guid, vendor in self.vendors.items()
                        if guid in visible_vendors
                        for item in self._affordable_stock(vendor, snapshot)
                    }
                ),
            ),
            "follow_road": ("heading", self._road_headings(snapshot)),
            "track": (
                "skill_id",
                [
                    row["id"]
                    for row in snapshot["professions"]
                    if row["id"] in TRACKING_RESOURCE_KEYS
                    and not snapshot["tracked_resources"][TRACKING_RESOURCE_KEYS[row["id"]]]
                ],
            ),
            "gather": (
                "target",
                list(
                    dict.fromkeys(
                        label
                        for row in snapshot["tracked_nodes"]
                        for label in (row["name"], row["guid"])
                        if label
                    )
                ),
            ),
            "craft": ("recipe", [row["recipe"] for row in snapshot["recipes"] if row["can_craft"]]),
        }

    def observations(self, snapshot):
        inputs = self.observed_inputs(snapshot)
        recipes = snapshot["recipes"][:8]
        counts: Counter[int] = Counter()
        item_names = {}
        for item in snapshot["inventory"]:
            entry = item["entry"]
            counts[entry] += item["count"]
            item_names[entry] = item.get("name")
        recipe_items = {
            item["item"]: item["name"]
            for recipe in recipes
            for items in (recipe["reagents"], recipe["outputs"])
            for item in items
        }
        carried = [
            {
                "name": recipe_items.get(entry) or item_names[entry],
                "item": entry,
                "count": counts[entry],
            }
            for entry in sorted(counts, key=lambda entry: entry not in recipe_items)
            if counts[entry] > 0
        ]
        purchases = sorted(
            reversed(self.purchases.values()),
            key=lambda row: row["item"] not in recipe_items,
        )
        vendor_in_range = self.vendor and any(
            unit["guid"] == self.vendor["guid"] and unit["distance"] <= 6
            for unit in snapshot["nearby"]
        )
        return {
            "current_profession_state": {
                "learned_professions": [
                    {"name": row["name"], "skill_id": row["id"], "skill_value": row["value"]}
                    for row in snapshot["professions"]
                ],
                "carried_items": carried[:12],
                "confirmed_purchases": [
                    {**row, "quantity_carried": counts[row["item"]]} for row in purchases[:6]
                ],
                "recipes": [
                    {
                        "name": recipe["name"],
                        "recipe": recipe["recipe"],
                        "can_craft": recipe["can_craft"],
                        "missing_reagents": [
                            {key: row[key] for key in ("name", "item", "missing")}
                            for row in recipe["missing_reagents"]
                        ],
                    }
                    for recipe in recipes
                ],
            },
            "active_resource_tracking": [
                name
                for name in TRACKING_RESOURCE_KEYS.values()
                if snapshot["tracked_resources"][name]
            ],
            "nearby_road_headings": inputs["follow_road"][1],
            "visible_tracked_nodes": [
                [node["name"], node["guid"], node["distance"], node["required_skill"]]
                for node in snapshot["tracked_nodes"][:12]
            ],
            "trainers_to_open": inputs["open_trainer"][1],
            "vendors_to_open": inputs["open_vendor"][1],
            "open_trainer_offers": {
                "target": self.trainer["target"],
                "offers": [
                    row for row in self.trainer["offers"] if row["offer"] in inputs["train"][1]
                ],
            }
            if self.trainer and inputs["train"][1]
            else None,
            "open_vendor": self.vendor["target"] if vendor_in_range else None,
            "observed_vendor_catalogues": [
                {
                    "vendor": vendor["target"],
                    "stock_count": len(vendor["items"]),
                    "stock_preview": sorted(
                        vendor["items"], key=lambda row: row["entry"] not in recipe_items
                    )[:8],
                    "affordable_items": sorted(self._affordable_stock(vendor, snapshot)),
                }
                for vendor in list(self.vendors.values())[-6:]
            ],
        }

    def vendor_inspection(self, snapshot):
        for vendor in self.vendors.values():
            affordable = self._affordable_stock(vendor, snapshot)
            for item in vendor["items"]:
                yield {
                    "vendor": vendor["target"],
                    "vendor_guid": vendor["guid"],
                    "observed_sequence": vendor["observed_sequence"],
                    **item,
                    "affordable": item["entry"] in affordable,
                }
