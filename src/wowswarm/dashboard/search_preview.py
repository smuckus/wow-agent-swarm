"""Bounded metadata and the exact local JPEG submitted to map search."""

import base64
import binascii

MAX_SEARCH_IMAGE = 256 * 1024
MAX_SEARCH_PREVIEW_BODY = 384 * 1024
MAX_SEARCH_PREVIEWS = 32

BOUNDS = ("north_top_yards", "north_bottom_yards", "west_left_yards", "west_right_yards")


def validate_preview(value: object) -> tuple[dict, bytes]:
    if not isinstance(value, dict):
        raise ValueError("Expected a map search preview")
    lookup = value.get("id")
    target = value.get("target")
    phase = value.get("phase")
    bounds = value.get("bounds")
    if (
        not isinstance(lookup, str)
        or not lookup.isascii()
        or not lookup.isdigit()
        or len(lookup) > 20
        or not isinstance(target, str)
        or not 0 < len(target) <= 160
        or phase not in ("submitted", "proposed", "failed")
        or not isinstance(bounds, dict)
        or any(type(bounds.get(key)) is not int or abs(bounds[key]) > 50000 for key in BOUNDS)
    ):
        raise ValueError("Invalid map search preview metadata")
    top, bottom, left, right = (bounds[key] for key in BOUNDS)
    if top <= bottom or left <= right:
        raise ValueError("Invalid map search image bounds")

    try:
        image = base64.b64decode(value.get("jpeg", ""), validate=True)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("Invalid map search JPEG") from exc
    if not 4 <= len(image) <= MAX_SEARCH_IMAGE or not (
        image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9")
    ):
        raise ValueError("Invalid map search JPEG")

    preview = {
        "id": lookup,
        "target": target,
        "phase": phase,
        "bounds": {k: bounds[k] for k in BOUNDS},
    }
    if phase == "proposed":
        point = value.get("point")
        if (
            not isinstance(point, dict)
            or any(
                type(point.get(key)) is not int or abs(point[key]) > 1000
                for key in ("north", "west")
            )
            or type(point.get("waypoint")) is not int
            or not 1 <= point["waypoint"] <= 8
            or point.get("route") not in ("scout", "road")
        ):
            raise ValueError("Invalid map search waypoint")
        preview["point"] = {key: point[key] for key in ("north", "west", "waypoint", "route")}
    return preview, image
