"""Settings for talking to the local server, read from the environment and `.env`."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def parse_env_file(text: str) -> dict[str, str]:
    """Parse the simple KEY=value format of `.env` (comments, blank lines, optional quotes)."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def find_env_file(start: Path | None = None) -> Path | None:
    """Return the nearest `.env` at or above `start` (default: the working directory)."""
    here = (start or Path.cwd()).resolve()
    for directory in (here, *here.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def load_env(start: Path | None = None) -> dict[str, str]:
    """`.env` values overlaid with the process environment, which wins."""
    values: dict[str, str] = {}
    env_file = find_env_file(start)
    if env_file is not None:
        values.update(parse_env_file(env_file.read_text()))
    values.update(os.environ)
    return values


@dataclass(frozen=True)
class ServerSettings:
    host: str = "127.0.0.1"
    realmd_port: int = 3724
    world_port: int = 8085
    soap_port: int = 7878
    db_port: int = 3306
    db_user: str = "mangos"
    db_password: str = ""
    admin_account: str = ""
    admin_password: str = ""
    client_dir: str | None = None
    data_dir: str | None = None  # the server's data and logs (scripts/server)
    navigation_url: str | None = "http://127.0.0.1:8090"
    dashboard_url: str | None = "http://127.0.0.1:8091"
    world_host: str | None = None
    avoid_deep_water: bool = False

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ServerSettings:
        env = load_env() if env is None else env
        bind = env.get("WOWSWARM_BIND_ADDRESS", "127.0.0.1")
        return cls(
            host=env.get("WOWSWARM_HOST", "127.0.0.1" if bind in ("0.0.0.0", "") else bind),
            soap_port=int(env.get("WOWSWARM_SOAP_PORT", "7878")),
            db_port=int(env.get("WOWSWARM_DB_PORT", "3306")),
            db_password=env.get("WOWSWARM_DB_PASSWORD", ""),
            admin_account=env.get("WOWSWARM_ADMIN_ACCOUNT", "").upper(),
            admin_password=env.get("WOWSWARM_ADMIN_PASSWORD", ""),
            client_dir=env.get("WOWSWARM_CLIENT_DIR") or None,
            data_dir=os.path.expandvars(os.path.expanduser(env["WOWSWARM_DATA_DIR"]))
            if env.get("WOWSWARM_DATA_DIR")
            else None,
            dashboard_url=env.get("WOWSWARM_DASHBOARD_URL", "http://127.0.0.1:8091") or None,
            navigation_url=env.get("WOWSWARM_NAV_URL", "http://127.0.0.1:8090") or None,
            world_host=env.get("WOWSWARM_WORLD_HOST") or None,
        )

    def world_host_for(self, advertised_host: str) -> str:
        """Resolve the world endpoint for a realm-list address.

        A cloud deployment can advertise its reachable address to players while
        clients inside the Compose network connect directly to `mangosd`.
        """
        if self.world_host:
            return self.world_host
        if advertised_host in ("127.0.0.1", "localhost"):
            return self.host
        return advertised_host
