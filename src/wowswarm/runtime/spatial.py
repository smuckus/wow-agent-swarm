"""Rank competing search areas independently of the next reachable viewpoint."""

import math
import re
from dataclasses import dataclass, field

from wowswarm.client.road_signs import road_signs


def scout_endpoint(position, heading, yards):
    x, y, z = position
    angle = math.radians(EXPLORATION_HEADINGS[heading])
    return x + yards * math.cos(angle), y + yards * math.sin(angle), z


HEADINGS = {"N": 0, "NE": -45, "E": -90, "SE": -135, "S": 180, "SW": 135, "W": 90, "NW": 45}

EXPLORATION_HEADINGS = {
    **HEADINGS,
    "NNE": -22.5,
    "ENE": -67.5,
    "ESE": -112.5,
    "SSE": -157.5,
    "SSW": 157.5,
    "WSW": 112.5,
    "WNW": 67.5,
    "NNW": 22.5,
}

_BEARINGS = ("north", "northwest", "west", "southwest", "south", "southeast", "east", "northeast")
_SHORT = ("N", "NW", "W", "SW", "S", "SE", "E", "NE")
_DIRECTION = re.compile(r"\b(" + "|".join(_BEARINGS) + r")(?:ern|wards?)?\b")
_ROAD = re.compile(r"\b(?:road|path|trail|highway|fork|crossroads)\b")


def offset(origin, angle, distance):
    return origin[0] + distance * math.cos(angle), origin[1] + distance * math.sin(angle)


def in_area(character, name):
    """An exact client-reported location, independent of nearby entities."""
    location = character.get("location") or {}
    return (
        isinstance(name, str)
        and bool(name)
        and any((location.get(k) or "").casefold() == name.casefold() for k in ("zone", "subzone"))
    )


def named_dot(snapshot, name):
    """A single reported marker can support a prediction without granting sight."""
    if not isinstance(name, str) or not name:
        return None
    name = name.casefold()
    dots = [
        d for d in snapshot.get("minimap_turn_ins", ()) if (d.get("name") or "").casefold() == name
    ]
    return dots[0] if len(dots) == 1 else None


def dot_location(snapshot, name):
    """Coarse minimap estimate in world space. Never look up the spawn."""
    dot = named_dot(snapshot, name)
    p = snapshot["character"].get("position")
    if not dot or not p:
        return None
    if dot.get("bearing") not in _SHORT or not isinstance(dot.get("approx_yards"), (int, float)):
        return None
    vertical = dot.get("approx_vertical_yards", 0)
    if not isinstance(vertical, (int, float)) or not math.isfinite(vertical) or "z" not in p:
        return None
    xy = offset((p["x"], p["y"]), _SHORT.index(dot["bearing"]) * math.pi / 4, dot["approx_yards"])
    return (*xy, p["z"] + vertical)


@dataclass
class Region:
    center: tuple[float, float]
    evidence: str
    prior: float
    road: bool = False
    searched: float = 0
    blocked: int = 0
    height: float | None = None

    def __post_init__(self):
        self.center = tuple(self.center)

    def distance(self, p):
        return math.dist(self.center, p[:2])

    def score(self, here):
        return (
            self.prior
            * math.exp(-self.searched)
            * 0.3**self.blocked
            / (1 + self.distance(here) / 360)
        )


@dataclass
class Hypotheses:
    regions: dict[str, Region] = field(default_factory=dict)
    active: str | None = None
    origin_areas: list[str] = field(default_factory=list)

    @classmethod
    def restore(cls, data):
        return cls(
            {key: Region(**row) for key, row in data["regions"].items()},
            data["active"],
            data.get("origin_areas", []),
        )

    def choose(self, snapshot, origin, key, anchored):
        map_id, quest, name = key
        p = snapshot["character"]["position"]
        here = p["x"], p["y"]
        row = snapshot["quests"].get(quest, {})
        text = (
            " ".join(row.get(k) or "" for k in ("objective_text", "details", "title"))
            .casefold()
            .replace("$b", " ")
        )

        location = snapshot["character"].get("location") or {}
        if not self.origin_areas and math.dist(origin, here) <= 100:
            self.origin_areas = [
                location[k].casefold() for k in ("zone", "subzone") if location.get(k)
            ]

        def mentions(label):
            return label and (
                label.casefold() == name
                or (
                    label.casefold() not in self.origin_areas
                    and re.search(r"(?<!\w)" + re.escape(label.casefold()) + r"(?!\w)", text)
                )
            )

        def add(center, source, prior, road=False):
            identity = f"{source} {round(center[0] / 25)},{round(center[1] / 25)}"
            self.regions.setdefault(identity, Region(center, source, prior, road))

        # Directions refer to the speaker, never to the most recent waypoint.
        # A fan of near, far and lateral alternatives keeps the clue defeasible.
        if anchored:
            for match in list(_DIRECTION.finditer(text))[:4]:
                angle = _BEARINGS.index(match[1]) * math.pi / 4
                road = bool(_ROAD.search(text[max(0, match.start() - 75) : match.end() + 75]))
                for distance in (220, 460, 720, 1050, 1450):
                    for delta in (0, -math.pi / 6, math.pi / 6):
                        add(
                            offset(origin, angle + delta, distance),
                            match[1],
                            1 if not delta else 0.45,
                            road,
                        )
        for place in snapshot.get("travel", {}).get("places", ()):
            pos = place.get("position")
            if pos and place.get("map_id") == map_id and mentions(place.get("name")):
                center = pos["x"], pos["y"]
                if math.dist(origin, center) > 100:
                    add(center, "visited " + place["name"], 4, True)
        if (
            (area := location.get("subzone"))
            and mentions(area)
            and math.dist(origin, here) > 100
            and not any(r.evidence == "entered " + area for r in self.regions.values())
        ):
            add(here, "entered " + area, 6)
        for sign in road_signs(snapshot):
            label = sign["destination"]
            if mentions(label):
                angle = _SHORT.index(sign["arrow"]) * math.pi / 4
                for distance in (220, 480, 800):
                    add(
                        offset(sign["position"], angle, distance),
                        f"sign {label} {sign['arrow']}",
                        5,
                        True,
                    )

        if len(self.regions) > 64:
            self.regions = dict(
                sorted(self.regions.items(), key=lambda item: item[1].score(here), reverse=True)[
                    :64
                ]
            )
        self.active = None
        if dot := dot_location(snapshot, name):
            return Region(dot[:2], "minimap", 1, height=dot[2])
        if self.regions:
            best = max(self.regions, key=lambda k: self.regions[k].score(here))
            if self.regions[best].score(here) > 0.05:
                self.active = best
                return self.regions[best]
        return None

    def update(self, seen, blocked=False):
        if blocked and self.active:
            self.regions[self.active].blocked += 1
        # Evidence is actual line-of-sight coverage, never intended destinations.
        # One unobstructed scan near a center shifts attention to adjacent areas.
        for r in self.regions.values():
            r.searched += sum(math.exp(-((r.distance(p) / 100) ** 2)) for p in seen) / 14
