"""Local recovery from repeated failed ground routes in the same small area."""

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
    if not recent or "x" not in position or "y" not in position:
        return []
    here = position["x"], position["y"]
    local = []
    for step in reversed(recent[-18:]):
        point = step.get("position")
        if point is None or math.dist(point, here) > 85:
            break
        local.append(step)
    hard = [
        step
        for step in local
        if any(error in (step.get("result") or "").lower() for error in _ROUTE_ERRORS)
    ]
    if not hard:
        return []
    stalled = [
        step
        for step in local
        if step in hard
        or (
            step["action"] in {"search_nearby", "move_by_bearing"}
            and ("Reached 0 of " in (step.get("result") or "") or step.get("result") == "partial")
        )
    ]
    # A disconnected patch can be wider than a single stuck position.
    # Multiple truncated bearings and exhausted search viewpoints warrant
    # probing for an exit. The navigator checks connectivity independently.
    truncated = {
        step.get("args", {}).get("heading")
        for step in stalled
        if step["action"] == "move_by_bearing" and step["result"] == "partial"
    }
    if len(truncated - {None}) >= 3 and len(hard) >= 3:
        return stalled
    close = []
    for step in local:
        if math.dist(step["position"], here) > 12:
            break
        if step in stalled:
            close.append(step)
    return close if len(close) >= 3 and any(s in hard for s in close) else []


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

    return SkillResult("needs_replan", "No walkable exit found.")


async def leave_water(ctx):
    snapshot = ctx.snapshot()
    map_id, _ = _point(snapshot)
    point = await ctx.action("find_dry_escape")
    current = ctx.snapshot().get("character") or {}
    if not point or not current.get("alive") or current.get("map_id") != map_id:
        return SkillResult("needs_replan", "No reachable shore on the current map.")
    move = await ctx.action("move_to", *point)
    if move["result"] == "arrived":
        return SkillResult("done", "Reached shore.")
    return SkillResult("needs_replan", move.get("reason") or move["result"])


async def unstuck(ctx):
    snapshot = ctx.snapshot()
    char = snapshot.get("character") or {}
    if (
        not char.get("alive")
        or not char.get("position")
        or snapshot.get("transport")
        or char.get("in_combat")
    ):
        return SkillResult("needs_replan", "Relocation unavailable.")
    map_id, start = _point(snapshot)
    unstuck = await ctx.action("unstuck")
    updated = ctx.snapshot()
    if not (updated.get("character") or {}).get("position"):
        return SkillResult("needs_replan", "Waiting for the player position after Unstuck.")
    end_map, end = _point(updated)
    relocated = end_map != map_id or math.dist(start[:2], end[:2]) >= 3
    if unstuck["result"] == "teleported" and relocated:
        return SkillResult("done", "Escaped the blocked area with the realm's Unstuck action.")
    reason = unstuck.get("reason") or "Unstuck did not clear the blocked position."
    return SkillResult("needs_replan", reason)
