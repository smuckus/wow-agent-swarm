"""Flight-master maps and taxi travel through the normal player UI."""

from __future__ import annotations

import math
import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import UNIT_NPC_FLAG_FLIGHTMASTER, F

PLAYER_FLIGHT_SPEED = 32.0


@dataclass(frozen=True)
class TaxiNode:
    node: int
    map_id: int
    x: float
    y: float
    z: float
    name: str


@dataclass(frozen=True)
class TaxiRoute:
    path: int
    source: int
    destination: int
    cost: int
    distance: float
    estimated_seconds: int


@dataclass(frozen=True)
class TaxiCatalog:
    nodes: dict[int, TaxiNode]
    routes_from: dict[int, tuple[TaxiRoute, ...]]


EMPTY_TAXI_CATALOG = TaxiCatalog({}, {})


def _read_string(strings: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(strings):
        return ""
    end = strings.find(b"\0", offset)
    if end == -1:
        return ""
    return strings[offset:end].decode("utf-8", "replace")


def _read_dbc(path: Path, minimum_fields: int):
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    strings_start = 20 + count * size
    if (
        magic != b"WDBC"
        or fields < minimum_fields
        or size != fields * 4
        or strings_start + string_size != len(data)
    ):
        raise ValueError(f"expected a valid {path.name}")
    return data, count, fields, size, data[strings_start:]


def read_taxi_catalog(nodes_path: Path, paths_path: Path, path_nodes_path: Path) -> TaxiCatalog:
    nodes_data, node_count, node_fields, node_size, node_strings = _read_dbc(nodes_path, 16)
    nodes = {}
    for index in range(node_count):
        offset = 20 + index * node_size
        node_id, map_id = struct.unpack_from("<II", nodes_data, offset)
        x, y, z = struct.unpack_from("<fff", nodes_data, offset + 8)
        name_offset = struct.unpack_from("<I", nodes_data, offset + 20)[0]
        if node_id:
            nodes[node_id] = TaxiNode(
                node=node_id,
                map_id=map_id,
                x=x,
                y=y,
                z=z,
                name=_read_string(node_strings, name_offset),
            )

    paths_data, path_count, _path_fields, path_size, _path_strings = _read_dbc(paths_path, 4)
    raw_paths = {}
    for index in range(path_count):
        path_id, source, destination, cost = struct.unpack_from(
            "<IIII", paths_data, 20 + index * path_size
        )
        if path_id:
            raw_paths[path_id] = (source, destination, cost)

    path_nodes_data, path_node_count, _pf, path_node_size, _ps = _read_dbc(path_nodes_path, 9)
    path_points: dict[int, list[tuple[int, int, float, float, float]]] = {}
    for index in range(path_node_count):
        offset = 20 + index * path_node_size
        path_id, node_index, map_id = struct.unpack_from("<III", path_nodes_data, offset + 4)
        x, y, z = struct.unpack_from("<fff", path_nodes_data, offset + 16)
        path_points.setdefault(path_id, []).append((node_index, map_id, x, y, z))

    routes_from: dict[int, list[TaxiRoute]] = {}
    for path_id, (source, destination, cost) in raw_paths.items():
        points = sorted(path_points.get(path_id, []))
        distance = sum(
            math.dist(left[2:5], right[2:5])
            for left, right in zip(points, points[1:], strict=False)
            if left[1] == right[1]
        )
        route = TaxiRoute(
            path=path_id,
            source=source,
            destination=destination,
            cost=cost,
            distance=distance,
            estimated_seconds=max(1, round(distance / PLAYER_FLIGHT_SPEED)),
        )
        routes_from.setdefault(source, []).append(route)
    return TaxiCatalog(
        nodes=nodes,
        routes_from={
            source: tuple(sorted(routes, key=lambda item: item.destination))
            for source, routes in routes_from.items()
        },
    )


def _dbc_path(filename: str, data_dir: str | None) -> Path | None:
    root_text = data_dir or os.environ.get("WOWSWARM_DATA_DIR")
    if not root_text:
        return None
    root = Path(root_text)
    for relative in (
        Path("mangosd/extracted-data/5875/dbc"),
        Path("extracted-data/5875/dbc"),
        Path("5875/dbc"),
    ):
        candidate = root / relative / filename
        if candidate.is_file():
            return candidate
    return None


@lru_cache(maxsize=4)
def _cached_taxi_catalog(
    nodes_path: str,
    paths_path: str,
    path_nodes_path: str,
    nodes_mtime: int,
    paths_mtime: int,
    path_nodes_mtime: int,
) -> TaxiCatalog:
    del nodes_mtime, paths_mtime, path_nodes_mtime
    try:
        return read_taxi_catalog(Path(nodes_path), Path(paths_path), Path(path_nodes_path))
    except (OSError, ValueError, struct.error):
        return EMPTY_TAXI_CATALOG


def load_taxi_catalog(data_dir: str | None = None) -> TaxiCatalog:
    paths = [
        _dbc_path(filename, data_dir)
        for filename in ("TaxiNodes.dbc", "TaxiPath.dbc", "TaxiPathNode.dbc")
    ]
    if any(path is None for path in paths):
        return EMPTY_TAXI_CATALOG
    resolved = [path.resolve() for path in paths]
    try:
        mtimes = tuple(path.stat().st_mtime_ns for path in resolved)
    except OSError:
        return EMPTY_TAXI_CATALOG
    return _cached_taxi_catalog(*(str(path) for path in resolved), *mtimes)


def _mask_node_known(words: list[int], node: int) -> bool:
    if node <= 0:
        return False
    index = node - 1
    word = index // 32
    return word < len(words) and bool(words[word] & (1 << (index % 32)))


def _node_payload(node: TaxiNode) -> dict:
    return {
        "node": node.node,
        "name": node.name,
        "map_id": node.map_id,
        "position": {"x": round(node.x, 2), "y": round(node.y, 2), "z": round(node.z, 2)},
    }


class FlightMixin:
    def _reset_flight_observations(self) -> None:
        self.flight: dict | None = None

    def _flightmaster_error(self, flightmaster: int) -> str | None:
        creature = self.objects.get(flightmaster)
        if (
            creature is None
            or creature.kind != "creature"
            or not int(creature.fields.get(F.UNIT_NPC_FLAGS, 0)) & UNIT_NPC_FLAG_FLIGHTMASTER
            or int(creature.fields.get(F.UNIT_HEALTH, 1)) <= 0
        ):
            return "flightmaster_not_visible"
        position = creature.current_position()
        if position is None or self.position is None or position.distance_to(self.position) > 5:
            return "flightmaster_out_of_range"
        if self.conn is None:
            return "not_connected"
        return None

    async def flight_map(self, flightmaster: int) -> dict:
        async with self._actions:
            action = "flight_map"
            if error := self._flightmaster_error(flightmaster):
                return self._failure(action, error, flightmaster=guid_text(flightmaster))

            def show_reply(packet) -> bool:
                return packet.name == "SMSG_SHOWTAXINODES" and packet.message.guid == flightmaster

            reply = await self._game_request(
                action,
                packets.CMSG_TAXIQUERYAVAILABLENODES,
                packets.guid_body(flightmaster),
                lambda p: show_reply(p) or p.name == "SMSG_NEW_TAXI_PATH",
                flightmaster=guid_text(flightmaster),
            )
            if reply is None:
                return self._failure(action, "timeout")
            if reply.name == "SMSG_NEW_TAXI_PATH":
                reply = await self._game_request(
                    "flight_map_refresh",
                    packets.CMSG_TAXIQUERYAVAILABLENODES,
                    packets.guid_body(flightmaster),
                    show_reply,
                    flightmaster=guid_text(flightmaster),
                )
                if reply is None:
                    return self._failure(action, "timeout")
            if reply.name != "SMSG_SHOWTAXINODES":
                return self._failure(action, "unexpected_response")

            current_node = int(reply.message.nearest_node)
            mask = [int(word) for word in reply.message.nodes]
            known_ids = sorted(
                node_id
                for node_id in range(1, len(mask) * 32 + 1)
                if _mask_node_known(mask, node_id)
            )
            if current_node and current_node not in known_ids:
                known_ids.append(current_node)
                known_ids.sort()
            catalog = load_taxi_catalog(self.settings.data_dir)
            known_nodes = []
            for node_id in known_ids:
                if node := catalog.nodes.get(node_id):
                    known_nodes.append(_node_payload(node))
                else:
                    known_nodes.append(
                        {"node": node_id, "name": "", "map_id": None, "position": None}
                    )
            known = set(known_ids)
            destinations = []
            for route in catalog.routes_from.get(current_node, ()):
                if route.destination not in known:
                    continue
                target = catalog.nodes.get(route.destination)
                destinations.append(
                    {
                        "node": route.destination,
                        "name": target.name if target else "",
                        "map_id": target.map_id if target else None,
                        "position": {
                            "x": round(target.x, 2),
                            "y": round(target.y, 2),
                            "z": round(target.z, 2),
                        }
                        if target
                        else None,
                        "path": route.path,
                        "cost": route.cost,
                        "estimated_seconds": route.estimated_seconds,
                    }
                )
            screen = {
                "flightmaster": guid_text(flightmaster),
                "current_node": current_node,
                "known_nodes": known_nodes,
                "destinations": destinations,
            }
            self.flight = {"guid": flightmaster, **screen}
            self.journal.record("flight_map", **screen)
            self._travel_on_flight_map(screen)
            return {"result": "opened", **screen}

    async def fly_to(self, flightmaster: int, destination_node: int) -> dict:
        async with self._actions:
            action = "fly_to"
            if error := self._flightmaster_error(flightmaster):
                return self._failure(action, error, flightmaster=guid_text(flightmaster))
            if (
                not self.flight
                or self.flight.get("guid") != flightmaster
                or self.flight.get("current_node") is None
            ):
                return self._failure(action, "flight_map_not_open")
            source_node = int(self.flight["current_node"])
            destination = next(
                (
                    row
                    for row in self.flight.get("destinations", [])
                    if row.get("node") == destination_node
                ),
                None,
            )
            if destination is None:
                return self._failure(
                    action,
                    "route_not_available",
                    flightmaster=guid_text(flightmaster),
                    destination_node=destination_node,
                )

            money_before = self.money
            teleports_before = len(self.journal.query(["teleported"]))
            reply = await self._game_request(
                action,
                packets.CMSG_ACTIVATETAXI,
                packets.activate_taxi(flightmaster, source_node, destination_node),
                lambda p: p.name == "SMSG_ACTIVATETAXIREPLY",
                flightmaster=guid_text(flightmaster),
                destination_node=destination_node,
            )
            if reply is None:
                self._travel_on_flight_failed(
                    flightmaster, source_node, destination_node, "timeout"
                )
                return self._failure(action, "timeout")
            if reply.message.reply != wm.ActivateTaxiReply.OK:
                reason = reason_name(reply.message.reply)
                self._travel_on_flight_failed(flightmaster, source_node, destination_node, reason)
                return self._failure(
                    action,
                    reason,
                    flightmaster=guid_text(flightmaster),
                    destination_node=destination_node,
                )
            self.journal.record(
                "flight_started",
                flightmaster=guid_text(flightmaster),
                from_node=source_node,
                to_node=destination_node,
                cost=destination["cost"],
            )
            self.flight = None

            catalog = load_taxi_catalog(self.settings.data_dir)
            target = catalog.nodes.get(destination_node)
            timeout = min(
                300.0,
                max(90.0, float(destination.get("estimated_seconds") or 0) + 30.0),
            )

            def arrived() -> bool:
                if len(self.journal.query(["teleported"])) <= teleports_before:
                    return False
                if target is None:
                    return True
                if self.position is None or self.map_id != target.map_id:
                    return False
                return (
                    math.dist(
                        (self.position.x, self.position.y, self.position.z),
                        (target.x, target.y, target.z),
                    )
                    <= 10.0
                )

            if not await self.wait_until(arrived, timeout=timeout):
                self._travel_on_flight_failed(
                    flightmaster, source_node, destination_node, "arrival_timeout"
                )
                return self._failure(
                    action,
                    "arrival_timeout",
                    flightmaster=guid_text(flightmaster),
                    destination_node=destination_node,
                )
            result = {
                "result": "arrived",
                "flightmaster": guid_text(flightmaster),
                "from_node": source_node,
                "to_node": destination_node,
                "cost": destination["cost"],
                "money_spent": max(0, money_before - self.money),
                "position": self.position.rounded() if self.position else None,
            }
            self.journal.record(
                "flight_arrived",
                **{key: value for key, value in result.items() if key != "result"},
            )
            self._travel_on_flight_result(result)
            return result

    def _on_SMSG_NEW_TAXI_PATH(self, _m) -> None:
        self.journal.record("new_taxi_path")

    def _on_SMSG_TAXINODE_STATUS(self, m) -> None:
        self.journal.record(
            "taxi_node_status",
            flightmaster=guid_text(int(m.guid)),
            known=bool(m.taxi_mask_node_known),
        )
