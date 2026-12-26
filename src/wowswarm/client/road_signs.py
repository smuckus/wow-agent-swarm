"""Arrow bearings from visible sign models. Signs do not reveal destination positions."""

import math

# Model-local pointer axes in quarter turns from the object's facing. Calibrated
# against colocated boards and bearings to the areas named on the boards.
POINTER_AXIS = {26: 1, 27: 1, 308: 2, 309: 0, 386: 1}


def sign_bearing(display, orientation):
    from wowswarm.client.factions import compass_bearing

    if display not in POINTER_AXIS or orientation is None:
        return None
    angle = orientation + POINTER_AXIS[display] * math.pi / 2
    return compass_bearing(math.cos(angle), math.sin(angle))


def road_signs(snapshot, radius=125):
    """Return remembered arrows relative to the post, closest first."""
    from wowswarm.client.factions import compass_bearing

    char = snapshot["character"]
    here = char.get("position")
    if not here:
        return []
    result = []
    for row in snapshot.get("travel", {}).get("connections", ()):
        if (
            "world_sign" not in row.get("sources", ())
            or (row.get("source") or {}).get("map_id") != char["map_id"]
        ):
            continue
        for event in reversed(row.get("evidence", ())):
            if event.get("source") != "world_sign":
                continue
            details = event["details"]
            p = details.get("sign_position") or {}
            heading = sign_bearing(details.get("display_id"), p.get("o"))
            if not heading or not details.get("name"):
                break
            dx, dy = p["x"] - here["x"], p["y"] - here["y"]
            distance = math.hypot(dx, dy)
            if distance <= radius:
                result.append(
                    dict(
                        destination=details["name"],
                        arrow=heading,
                        post_bearing=compass_bearing(dx, dy),
                        post_yards=round(distance),
                        position=(p["x"], p["y"]),
                    )
                )
            break
    return sorted(result, key=lambda r: r["post_yards"])
