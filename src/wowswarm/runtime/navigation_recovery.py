"""Local recovery from repeated failed ground routes in the same small area."""

import asyncio
import math

from wowswarm.navigation import NavigationError
from wowswarm.runtime.replay_protocol import SkillResult

_ROUTE_ERRORS = (
    "no route",
    "no reachable search viewpoint",
    "no navigation mesh",
    "off mesh",
    "off-mesh",
)
_ESCAPE_YARDS = 12.0
LOCAL_EXIT_ONLY = "Escaped on foot. The onward route is still blocked."


def blocked_routes(position: dict, recent: list[dict]) -> list[dict]:
    """Require repeated route evidence near the current point, not just inactivity."""
    local = []
    for step in reversed(recent[-18:]):
        point = step.get("position")
        if point is None or math.dist(point, (position["x"], position["y"])) > 12:
            break
        local.append(step)
    hard = [
        step
        for step in local
        if any(error in step.get("result", "").lower() for error in _ROUTE_ERRORS)
    ]
    if not hard:
        return []
    stalled = [
        step
        for step in local
        if step in hard
        or (
            step["action"] in {"search", "scout"}
            and ("Reached 0 of " in step.get("result", "") or step.get("result") == "partial")
        )
    ]
    return stalled if len(stalled) >= 3 else []


def repeats_blocked_route(action: str, args: dict, blocked: list[dict]) -> bool:
    """Match failed routes across alternate approach skills aimed at the same target."""
    target = args.get("target")
    for row in blocked:
        if row["action"] == action and row["args"] == args:
            return True
        previous = row["args"].get("target")
        if (
            action in {"goto", "travel", "fight", "engage", row["action"]}
            and action != "search"
            and isinstance(target, str)
            and isinstance(previous, str)
            and target.strip().casefold() == previous.strip().casefold()
        ):
            return True
    return False


def _point(snapshot):
    char = snapshot["character"]
    return char["map_id"], tuple(char["position"][axis] for axis in ("x", "y", "z"))


async def recover_geometry(ctx) -> SkillResult:
    snapshot = ctx.snapshot()
    char = snapshot["character"]
    if (
        snapshot.get("transport")
        or not char.get("position")
        or snapshot.get("active_cast")
        or snapshot.get("channel")
    ):
        return SkillResult("needs_replan", "Movement recovery is temporarily unavailable.")
    map_id, start = _point(snapshot)
    destination = getattr(ctx, "inputs", {}).get("destination")

    async def connected(end_map: int) -> bool:
        if destination is None or end_map != map_id:
            return True
        try:
            return await ctx.action("can_route_to", destination)
        except NavigationError:
            return False

    try:
        escape = await ctx.action(
            "find_walkable_escape",
            *((destination,) if destination is not None else ()),
        )
    except NavigationError as exc:
        return SkillResult("needs_replan", str(exc))
    if escape is not None:
        move = await ctx.action("move_to", *escape, max_yards=45)
        if move["result"] == "interrupted":
            return SkillResult("needs_replan", "Escape movement was interrupted.")
        snapshot = ctx.snapshot()
        char = snapshot["character"]
        end_map, end = _point(snapshot)
        yards = math.dist(start[:2], end[:2])
        if yards >= _ESCAPE_YARDS:
            if not await connected(end_map):
                return SkillResult("done", LOCAL_EXIT_ONLY)
            return SkillResult("done", f"Escaped the blocked area on foot ({yards:.1f} yards).")
        if char.get("in_combat"):
            return SkillResult("needs_replan", "Escape route stopped short during combat.")

    # Probing and movement are asynchronous. Never cast using pre-probe state.
    snapshot = ctx.snapshot()
    char = snapshot.get("character") or {}
    if (
        not char.get("position")
        or char.get("map_id") != map_id
        or snapshot.get("transport")
        or char.get("in_combat")
    ):
        return SkillResult("needs_replan", "Relocation unavailable after checking exits.")
    if not char["alive"]:
        return SkillResult("needs_replan", "No walkable exit for the ghost.")
    stone = next((item for item in snapshot["inventory"] if item.get("entry") == 6948), None)
    if stone is not None:
        cooldowns = await ctx.action("item_cooldowns", stone["guid"])
        if not any(cd.get("remaining_ms", 0) > 0 for cd in cooldowns.values()):
            use = await ctx.action("use_item", stone["guid"])
            if use["result"] in {"started", "launched"}:
                for _ in range(64):
                    await asyncio.sleep(0.25)
                    updated = ctx.snapshot()
                    # World transitions may briefly clear the player object.
                    current = updated.get("character") or {}
                    if current.get("map_id") is None or not current.get("position"):
                        continue
                    if not current["alive"]:
                        return SkillResult("needs_replan", "Died during the Hearthstone cast.")
                    end_map, end = _point(updated)
                    if end_map != map_id or math.dist(start[:2], end[:2]) >= _ESCAPE_YARDS:
                        if await connected(end_map):
                            return SkillResult(
                                "done",
                                "Escaped the blocked area with the Hearthstone.",
                            )
                        return SkillResult(
                            "needs_replan",
                            "Hearthstone arrived, but the onward route remains blocked.",
                        )
                return SkillResult("needs_replan", "Hearthstone relocation not confirmed.")

    unstuck = await ctx.action("unstuck")
    updated = ctx.snapshot()
    if not (updated.get("character") or {}).get("position"):
        return SkillResult("needs_replan", "Waiting for the player position after Unstuck.")
    end_map, end = _point(updated)
    relocated = end_map != map_id or math.dist(start[:2], end[:2]) >= 3
    if unstuck["result"] == "teleported" and relocated:
        if await connected(end_map):
            return SkillResult("done", "Escaped the blocked area with the realm's Unstuck action.")
        return SkillResult(
            "needs_replan",
            "Unstuck relocated the player, but the route remains blocked.",
        )
    reason = unstuck.get("reason") or "Unstuck did not clear the blocked position."
    return SkillResult("needs_replan", reason)
