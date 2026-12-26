"""Client for the navigation service (services/navigation): walkable paths on the
server's navigation meshes, with every point on the ground, and ground heights from
the server's own terrain and collision data."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class NavigationError(Exception):
    """The navigation service is unreachable or failed."""


@dataclass
class Path:
    status: str  # "complete", "partial" (ends at the closest reachable point) or "no_path"
    points: list[tuple[float, float, float]] = field(default_factory=list)
    length: float = 0.0
    reason: str | None = None

    @property
    def found(self) -> bool:
        return self.status in ("complete", "partial") and len(self.points) >= 2


class Navigator:
    def __init__(self, url: str, timeout: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _post(self, endpoint: str, body: dict, *, timeout: float | None = None) -> dict:
        request = urllib.request.Request(
            f"{self.url}{endpoint}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout if timeout is None else timeout
            ) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            raise NavigationError(f"{endpoint} failed (HTTP {exc.code}): {detail}") from exc
        except (OSError, ValueError) as exc:
            raise NavigationError(f"navigation service unreachable at {self.url}: {exc}") from exc

    def sight(self, map_id: int, eye: tuple[float, float, float], targets: list) -> list[bool]:
        clear = []
        for start in range(0, len(targets), 512):
            batch = targets[start : start + 512]
            result = self._post("/sight", {"map": map_id, "eye": eye, "targets": batch}, timeout=2)
            flags = result.get("clear") if isinstance(result, dict) else None
            if (
                not isinstance(flags, list)
                or len(flags) != len(batch)
                or any(type(x) is not bool for x in flags)
            ):
                raise NavigationError("invalid sight response")
            clear.extend(flags)
        return clear

    def path(
        self,
        map_id: int,
        start: tuple[float, float, float],
        end: tuple[float, float, float],
        step: float = 2.0,
        *,
        timeout: float | None = None,
    ) -> Path:
        data = self._post(
            "/path", {"map": map_id, "start": start, "end": end, "step": step}, timeout=timeout
        )
        return Path(
            status=data.get("status", "no_path"),
            points=[tuple(p) for p in data.get("points", [])],
            length=data.get("length", 0.0),
            reason=data.get("reason"),
        )

    def nearest(
        self, map_id: int, point: tuple[float, float, float], search=(5.0, 10.0, 5.0)
    ) -> tuple[float, float, float] | None:
        data = self._post("/nearest", {"map": map_id, "point": point, "search": search})
        return tuple(data["point"]) if data.get("found") else None

    def height(
        self, map_id: int, point: tuple[float, float, float], search: float = 10.0
    ) -> float | None:
        """The ground or floor under `point`, searching down from just above it, as the
        server finds it for creatures; None if there is none within `search` yards."""
        data = self._post("/height", {"map": map_id, "point": point, "search": search})
        return data["z"] if data.get("found") else None

    async def apath(self, *args, **kwargs) -> Path:
        return await asyncio.to_thread(self.path, *args, **kwargs)

    async def anearest(self, *args, **kwargs):
        return await asyncio.to_thread(self.nearest, *args, **kwargs)

    async def aheight(self, *args, **kwargs):
        return await asyncio.to_thread(self.height, *args, **kwargs)
