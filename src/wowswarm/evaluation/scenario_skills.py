"""Player-facing controls shared by the live benchmark adapters."""

from wowswarm.reference import load_manual
from wowswarm.runtime import SkillResult

from .profession_skills import PROFESSION_SKILLS, ProfessionSkills
from .quest_skills import HEADINGS, RADIUS, action_result, visible

TARGET = {"type": "string", "required": True, "minLength": 1}
ID = {"type": "integer", "required": True, "minimum": 1}


def _spec(description, **inputs):
    return {"description": description, "input_schema": inputs}


SCENARIO_SKILLS = {
    **{name: PROFESSION_SKILLS[name] for name in ("open_vendor", "buy", "open_trainer", "train")},
    "sell": _spec(
        "Sell units of a carried item to a visible vendor.", target=TARGET, item=ID, count=ID
    ),
    "buy_back": _spec(
        "Buy back a previously sold stack by its observed item GUID.", target=TARGET, guid=TARGET
    ),
    "unequip": _spec("Put the equipped item with this item ID into a bag.", item=ID),
    "learn_talent": _spec("Spend a point on a talent from the observed tree.", talent=ID),
    "bind_home": _spec("Bind at a visible innkeeper.", target=TARGET),
    "search_manual": _spec("Search the WoW 1.12.1 mechanics manual.", query=TARGET),
    "read_manual": _spec(
        "Read a manual entry by the ID returned from search_manual.", entry=TARGET
    ),
    "cancel_aura": _spec("Remove a cancelable aura from yourself.", spell=ID),
    "say": _spec("Speak locally so nearby characters can hear you.", message=TARGET),
    "join_party": _spec("Accept the currently observed party invitation."),
    "gossip": _spec(
        "Select an option ID from the open dialogue.",
        option={"type": "integer", "minimum": 0, "required": True},
    ),
    "read_object": _spec("Read a visible sign or other readable object.", target=TARGET),
    "follow_road": _spec(
        "Follow a nearby road in a compass direction.",
        heading={"type": "string", "enum": list(HEADINGS), "required": True},
        yards=ID,
    ),
    "open_flight_map": _spec("Open a flight map at a visible flight master.", target=TARGET),
    "fly": _spec("Take a flight from the open flight map to an observed node.", node=ID),
    "board": _spec("Board the visible transport by its name or GUID.", target=TARGET),
    "disembark": _spec("Leave the transport currently being ridden."),
}

SCENARIO_ACTIONS = (
    "list_vendor_stock",
    "buy_item",
    "sell_item",
    "buyback_item",
    "list_trainer",
    "train_spell",
    "observe_recipes",
    "unequip_item",
    "learn_talent",
    "bind_home",
    "cancel_aura",
    "say",
    "accept_invite",
    "select_gossip",
    "read_object",
    "follow_road",
    "flight_map",
    "fly_to",
    "board_transport",
    "leave_transport",
)


class ScenarioSkills(ProfessionSkills):
    def __init__(self, sightings, player, skills):
        super().__init__(sightings)
        self.player = player
        self.skills = frozenset(skills)
        self.manual_result = None
        self.flight = None

    async def _near(self, ctx, flag=None):
        unit = visible(ctx.snapshot(radius=RADIUS), ctx.inputs["target"])
        if unit is None or (flag and not unit.get(flag)):
            return None, SkillResult("needs_replan", "requested service target is not visible")
        moved = await self._approach(ctx, unit)
        return int(unit["guid"], 16), moved

    async def sell(self, ctx):
        vendor, move = await self._near(ctx, "is_vendor")
        if move.status != "done":
            return move
        item = next(
            (row for row in ctx.snapshot()["inventory"] if row["entry"] == ctx.inputs["item"]), None
        )
        if item is None:
            return SkillResult("needs_replan", "requested item is not in the bags")
        return action_result(
            await ctx.action("sell_item", int(item["guid"], 16), vendor, ctx.inputs["count"]),
            "sold",
        )

    async def buy_back(self, ctx):
        vendor, move = await self._near(ctx, "is_vendor")
        if move.status != "done":
            return move
        item = next(
            (
                row
                for row in ctx.snapshot()["buyback"]
                if row["guid"].casefold() == ctx.inputs["guid"].casefold()
            ),
            None,
        )
        if item is None:
            return SkillResult("needs_replan", "requested buyback stack is not observed")
        return action_result(
            await ctx.action("buyback_item", int(item["guid"], 16), vendor), "bought_back"
        )

    async def unequip(self, ctx):
        item = next(
            (
                row
                for row in ctx.snapshot()["equipment"]
                if row and row["entry"] == ctx.inputs["item"]
            ),
            None,
        )
        if item is None:
            return SkillResult("needs_replan", "requested item is not equipped")
        return action_result(await ctx.action("unequip_item", int(item["guid"], 16)), "unequipped")

    async def learn_talent(self, ctx):
        return action_result(await ctx.action("learn_talent", ctx.inputs["talent"]), "learned")

    async def bind_home(self, ctx):
        guid, move = await self._near(ctx, "is_innkeeper")
        if move.status != "done":
            return move
        return action_result(await ctx.action("bind_home", guid), "bound")

    async def search_manual(self, ctx):
        self.manual_result = load_manual().search(ctx.inputs["query"], limit=4)
        return SkillResult("done", "manual search returned entry IDs")

    async def read_manual(self, ctx):
        result = load_manual().get(ctx.inputs["entry"])
        self.manual_result = result
        if not result["found"]:
            return SkillResult("needs_replan", "manual entry was not found")
        return SkillResult("done", f"read manual entry {result['entry']['id']}")

    async def cancel_aura(self, ctx):
        return action_result(await ctx.action("cancel_aura", ctx.inputs["spell"]), "removed")

    async def say(self, ctx):
        await ctx.action("say", ctx.inputs["message"])
        return SkillResult("done", "spoke locally")

    async def join_party(self, ctx):
        return action_result(await ctx.action("accept_invite"), "joined")

    async def gossip(self, ctx):
        dialog = ctx.snapshot().get("dialog") or {}
        option = ctx.inputs["option"]
        if not any(row["id"] == option for row in dialog.get("options", ())):
            return SkillResult("needs_replan", "option is not in the open dialogue")
        return action_result(await ctx.action("select_gossip", dialog["guid"], option), "opened")

    async def read_object(self, ctx):
        guid, move = await self._near(ctx)
        if move.status != "done":
            return move
        return action_result(await ctx.action("read_object", guid), "opened")

    async def open_flight_map(self, ctx):
        guid, move = await self._near(ctx, "is_flightmaster")
        if move.status != "done":
            return move
        result = await ctx.action("flight_map", guid)
        if "current_node" in result:
            self.flight = (guid, result)
            return SkillResult("done", "flight map opened")
        return action_result(result, "opened")

    async def fly(self, ctx):
        node = ctx.inputs["node"]
        if not self.flight or not any(
            row["node"] == node for row in self.flight[1]["destinations"]
        ):
            return SkillResult("needs_replan", "destination is not on an open flight map")
        guid, _ = self.flight
        return action_result(await ctx.action("fly_to", guid, node), "arrived")

    async def board(self, ctx):
        target = ctx.inputs["target"].casefold()
        transports = ctx.snapshot()["transports"]
        for row in transports:
            if target in {str(row.get("name", "")).casefold(), str(row["guid"]).casefold()}:
                guid = int(row["guid"], 16) if isinstance(row["guid"], str) else row["guid"]
                return action_result(await ctx.action("board_transport", guid), "boarded")
        return SkillResult("needs_replan", "transport is not observed")

    async def disembark(self, ctx):
        return action_result(await ctx.action("leave_transport"), "disembarked")

    def benchmark_observations(self, snapshot):
        facts = {}
        if "open_vendor" in self.skills:
            facts["vendor_stock"] = [
                {key: row[key] for key in ("entry", "name", "price", "bundle_size")}
                for row in (self.vendor or {}).get("items", ())[:16]
            ]
            facts["buyback"] = snapshot["buyback"]
        if "open_trainer" in self.skills:
            facts["trainer_offers"] = [
                row for row in (self.trainer or {}).get("offers", ()) if row["state"] == "available"
            ][:12]
        if "unequip" in self.skills:
            facts["equipped"] = [
                {key: row[key] for key in ("entry", "name", "slot")}
                for row in snapshot["equipment"]
                if row
            ]
        if "learn_talent" in self.skills:
            facts["talent_points"] = snapshot["talent_points"]
            facts["available_talents"] = [
                {key: row[key] for key in ("id", "name", "current_rank")}
                for branch in self.player.talents()["tabs"]
                for row in branch["talents"]
                if row["can_learn"]
            ][:24]
        if "bind_home" in self.skills:
            facts["home"] = snapshot["home"]
        if "cancel_aura" in self.skills:
            facts["current_auras"] = snapshot["character"].get("auras", [])
        if "join_party" in self.skills:
            facts["party"] = snapshot["party"]
            facts["local_chat"] = self.player.events(("chat",))[-5:]
        if "gossip" in self.skills:
            facts["gossip"] = (snapshot["dialog"] or {}).get("options")
        if "read_object" in self.skills:
            facts["readable"] = snapshot["readable"]
        if "follow_road" in self.skills:
            facts["road_headings"] = self._road_headings(snapshot)
        if "open_flight_map" in self.skills:
            facts["flight_map"] = self.flight[1] if self.flight else None
        if "board" in self.skills:
            facts["observed_transports"] = snapshot["transports"][:6]
            facts["transport_ride"] = snapshot["transport"]
        if self.manual_result:
            facts["manual_result"] = self.manual_result
        return facts
