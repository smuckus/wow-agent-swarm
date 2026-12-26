"""Scheduled boats, zeppelins, trams and other moving transports.

In 1.12.1 the server creates moving transport game objects with
``UPDATEFLAG_TRANSPORT`` and sends their path progress in the movement block.
Boats and zeppelins reconstruct their route from the local ``TaxiPathNode`` DBC
and the game-object template fields. Trams, elevators and similar type-11
transports reconstruct their local animation from ``TransportAnimation``. In
both cases boarding is done exactly as a player does it: the character stands
at a station and sends a movement packet with ``MOVEFLAG_ONTRANSPORT``, the full
transport GUID and a local deck offset. The server then moves the passenger
with the transport.
"""

from __future__ import annotations

import asyncio
import bisect
import copy
import math
import os
import struct
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text
from wowswarm.client.objects import F, Position, as_float
from wowswarm.reference.matching import numeric_reference, ranked_name_matches

TWO_PI = 2.0 * math.pi
ELEVATOR_TRANSPORT_GAMEOBJECT_TYPE = 11
TRANSPORT_GAMEOBJECT_TYPE = 15
TRANSPORT_GAMEOBJECT_TYPES = {
    ELEVATOR_TRANSPORT_GAMEOBJECT_TYPE,
    TRANSPORT_GAMEOBJECT_TYPE,
}
TRANSPORT_STOP_FLAG = 0x02
TRANSPORT_PASSENGER_RANGE = 65.0
TRANSPORT_DOCK_VIEW_YARDS = 500.0
TRANSPORT_POLL_INTERVAL_S = 0.25
TRANSPORT_HEARTBEAT_INTERVAL_S = 0.5


@dataclass(frozen=True)
class TaxiPathNode:
    id: int
    path_id: int
    node_index: int
    map_id: int
    x: float
    y: float
    z: float
    action_flag: int
    delay: int


@dataclass(frozen=True)
class TransportSpan:
    start_ms: int
    duration_ms: int
    start_dist: float
    accelerates: bool
    decelerates: bool

    def distance(self, elapsed_ms: float, speed: float, accel: float) -> float:
        t = max(0.0, elapsed_ms) * 0.001
        duration = self.duration_ms * 0.001
        accel_time = speed / accel

        def run_until(time_s: float) -> float:
            if not self.accelerates:
                return time_s * speed
            if time_s <= accel_time:
                return 0.5 * accel * time_s * time_s
            return (time_s - accel_time) * speed + 0.5 * speed * accel_time

        ramp = min(duration * 0.5 if self.accelerates else duration, accel_time)
        brake_start = duration - ramp
        if not self.decelerates or t <= brake_start:
            return run_until(t)
        delta = t - brake_start
        return run_until(brake_start) + (ramp * accel - 0.5 * accel * delta) * delta


@dataclass
class TransportFrame:
    node_index: int
    map_id: int
    x: float
    y: float
    z: float
    action_flag: int
    delay_seconds: int
    orientation: float
    arrive_ms: int = 0
    depart_ms: int = 0
    next_arrive_ms: int = 0
    teleport: bool = False
    update: bool = False
    spline_index: int = 1
    spline_len: float = 0.0
    leg_points: tuple[tuple[float, float, float], ...] = ()
    leg_length: float = 0.0
    span: TransportSpan | None = None


@dataclass(frozen=True)
class TransportStop:
    node_index: int
    map_id: int
    x: float
    y: float
    z: float
    orientation: float
    arrive_ms: int
    depart_ms: int


@dataclass(frozen=True)
class TransportState:
    map_id: int
    x: float
    y: float
    z: float
    orientation: float
    stopped: bool
    phase_ms: float
    node_index: int


@dataclass
class TransportSchedule:
    entry: int
    path_id: int
    speed: float
    accel: float
    period_ms: int
    frames: tuple[TransportFrame, ...]
    stops: tuple[TransportStop, ...]

    def phase_at(self, progress_ms: int, observed_at: float, now: float | None = None) -> float:
        elapsed_ms = max(0.0, (time.monotonic() if now is None else now) - observed_at) * 1000.0
        return (float(progress_ms) + elapsed_ms) % float(self.period_ms)

    def state_at_phase(self, phase_ms: float) -> TransportState | None:
        if self.period_ms <= 0:
            return None
        phase = float(phase_ms) % float(self.period_ms)
        for frame_index, frame in enumerate(self.frames):
            if frame.arrive_ms <= phase < frame.depart_ms:
                return TransportState(
                    map_id=frame.map_id,
                    x=frame.x,
                    y=frame.y,
                    z=frame.z,
                    orientation=frame.orientation,
                    stopped=True,
                    phase_ms=phase,
                    node_index=frame.node_index,
                )
            if (
                frame.next_arrive_ms > frame.depart_ms
                and frame.depart_ms <= phase < frame.next_arrive_ms
            ):
                if frame.span is None or frame.leg_length <= 0:
                    continue
                elapsed = phase - frame.span.start_ms
                distance = frame.span.start_dist + frame.span.distance(
                    elapsed, self.speed, self.accel
                )
                next_frame = (
                    self.frames[frame_index + 1] if frame_index + 1 < len(self.frames) else None
                )
                segment_end = next_frame.spline_len if next_frame is not None else frame.leg_length
                segment_length = max(0.0, segment_end - frame.spline_len)
                fraction = (
                    min(1.0, max(0.0, (distance - frame.spline_len) / segment_length))
                    if segment_length > 0
                    else 0.0
                )
                x, y, z = _catmull_eval(frame.leg_points, frame.spline_index, fraction)
                dx, dy, _dz = _catmull_derivative(frame.leg_points, frame.spline_index, fraction)
                orientation = (
                    _normalize_angle(math.atan2(dy, dx) + math.pi)
                    if abs(dx) > 1e-9 or abs(dy) > 1e-9
                    else frame.orientation
                )
                return TransportState(
                    map_id=frame.map_id,
                    x=x,
                    y=y,
                    z=z,
                    orientation=orientation,
                    stopped=False,
                    phase_ms=phase,
                    node_index=frame.node_index,
                )
        return None

    def next_stop(self, phase_ms: float, map_id: int | None = None) -> dict | None:
        if not self.stops:
            return None
        phase = float(phase_ms) % float(self.period_ms)
        best: dict | None = None
        for stop in self.stops:
            if map_id is not None and stop.map_id != map_id:
                continue
            if stop.arrive_ms <= phase < stop.depart_ms:
                wait_ms = 0.0
                docked = True
            elif phase < stop.arrive_ms:
                wait_ms = stop.arrive_ms - phase
                docked = False
            else:
                wait_ms = self.period_ms - phase + stop.arrive_ms
                docked = False
            if best is None or wait_ms < best["wait_ms"]:
                best = {
                    "node_index": stop.node_index,
                    "map_id": stop.map_id,
                    "position": {
                        "x": round(stop.x, 2),
                        "y": round(stop.y, 2),
                        "z": round(stop.z, 2),
                    },
                    "arrive_ms": stop.arrive_ms,
                    "depart_ms": stop.depart_ms,
                    "wait_ms": int(round(wait_ms)),
                    "docked": docked,
                }
        return best


@dataclass(frozen=True)
class TransportAnimationNode:
    id: int
    transport_entry: int
    time_ms: int
    x: float
    y: float
    z: float
    movement_id: int


@dataclass(frozen=True)
class ElevatorAnimationSample:
    time_ms: int
    x: float
    y: float
    z: float


@dataclass
class ElevatorTransportSchedule:
    """One periodic type-11 transport, already placed in its spawn frame."""

    entry: int
    map_id: int
    period_ms: int
    orientation: float
    samples: tuple[ElevatorAnimationSample, ...]
    stops: tuple[TransportStop, ...]

    def phase_at(self, progress_ms: int, observed_at: float, now: float | None = None) -> float:
        elapsed_ms = max(0.0, (time.monotonic() if now is None else now) - observed_at) * 1000.0
        return (float(progress_ms) + elapsed_ms) % float(self.period_ms)

    @staticmethod
    def _stop_window(stop: TransportStop, phase_ms: float, period_ms: int):
        duration = stop.depart_ms - stop.arrive_ms
        cycle = math.floor((phase_ms - stop.arrive_ms) / period_ms)
        for candidate in (cycle, cycle + 1):
            start = stop.arrive_ms + candidate * period_ms
            end = start + duration
            if start <= phase_ms < end:
                return start, end, True
            if start >= phase_ms:
                return start, end, False
        return None

    def _docked_stop(self, phase_ms: float) -> tuple[TransportStop, int, int] | None:
        for stop in self.stops:
            window = self._stop_window(stop, phase_ms, self.period_ms)
            if window is not None and window[2]:
                return stop, window[0], window[1]
        return None

    def _current_stop_node(self, phase_ms: float) -> int:
        best: tuple[int, int] | None = None
        for stop in self.stops:
            duration = stop.depart_ms - stop.arrive_ms
            base_depart = stop.arrive_ms + duration
            cycle = math.floor((phase_ms - base_depart) / self.period_ms)
            for candidate in (cycle - 1, cycle, cycle + 1):
                departure = base_depart + candidate * self.period_ms
                if departure <= phase_ms and (best is None or departure > best[0]):
                    best = (departure, stop.node_index)
        return best[1] if best is not None else (self.stops[0].node_index if self.stops else 0)

    def state_at_phase(self, phase_ms: float) -> TransportState | None:
        if self.period_ms <= 0 or not self.samples:
            return None
        phase = float(phase_ms) % float(self.period_ms)
        docked = self._docked_stop(phase)
        if docked is not None:
            stop = docked[0]
            return TransportState(
                map_id=self.map_id,
                x=stop.x,
                y=stop.y,
                z=stop.z,
                orientation=self.orientation,
                stopped=True,
                phase_ms=phase,
                node_index=stop.node_index,
            )

        times = [sample.time_ms for sample in self.samples]
        index = bisect.bisect_left(times, phase)
        if index <= 0:
            sample = self.samples[0]
            x, y, z = sample.x, sample.y, sample.z
        else:
            previous = self.samples[index - 1]
            if index >= len(self.samples):
                next_sample = previous
                index = len(self.samples)
            else:
                next_sample = self.samples[index]
            span = next_sample.time_ms - previous.time_ms
            fraction = 0.0 if span <= 0 else min(1.0, max(0.0, (phase - previous.time_ms) / span))
            x = previous.x + (next_sample.x - previous.x) * fraction
            y = previous.y + (next_sample.y - previous.y) * fraction
            z = previous.z + (next_sample.z - previous.z) * fraction
        return TransportState(
            map_id=self.map_id,
            x=x,
            y=y,
            z=z,
            orientation=self.orientation,
            stopped=False,
            phase_ms=phase,
            node_index=self._current_stop_node(phase),
        )

    def next_stop(self, phase_ms: float, map_id: int | None = None) -> dict | None:
        if not self.stops or (map_id is not None and map_id != self.map_id):
            return None
        phase = float(phase_ms) % float(self.period_ms)
        best: dict | None = None
        for stop in self.stops:
            window = self._stop_window(stop, phase, self.period_ms)
            if window is None:
                continue
            start, end, docked = window
            wait_ms = 0.0 if docked else max(0.0, start - phase)
            if best is not None and wait_ms >= best["wait_ms"]:
                continue
            best = {
                "node_index": stop.node_index,
                "map_id": stop.map_id,
                "position": {
                    "x": round(stop.x, 2),
                    "y": round(stop.y, 2),
                    "z": round(stop.z, 2),
                },
                "arrive_ms": stop.arrive_ms,
                "depart_ms": stop.depart_ms,
                "wait_ms": int(round(wait_ms)),
                "docked": docked,
                "remaining_ms": int(round(max(0.0, end - phase))) if docked else 0,
            }
        return best


TransportScheduleLike = TransportSchedule | ElevatorTransportSchedule


def _normalize_angle(angle: float) -> float:
    return angle % TWO_PI


def _catmull_eval(
    points: tuple[tuple[float, float, float], ...] | list[tuple[float, float, float]],
    index: int,
    t: float,
) -> tuple[float, float, float]:
    p0, p1, p2, p3 = points[index - 1], points[index], points[index + 1], points[index + 2]
    t2 = t * t
    t3 = t2 * t
    w0 = -0.5 * t3 + t2 - 0.5 * t
    w1 = 1.5 * t3 - 2.5 * t2 + 1.0
    w2 = -1.5 * t3 + 2.0 * t2 + 0.5 * t
    w3 = 0.5 * t3 - 0.5 * t2
    return (
        p0[0] * w0 + p1[0] * w1 + p2[0] * w2 + p3[0] * w3,
        p0[1] * w0 + p1[1] * w1 + p2[1] * w2 + p3[1] * w3,
        p0[2] * w0 + p1[2] * w1 + p2[2] * w2 + p3[2] * w3,
    )


def _catmull_derivative(
    points: tuple[tuple[float, float, float], ...] | list[tuple[float, float, float]],
    index: int,
    t: float,
) -> tuple[float, float, float]:
    p0, p1, p2, p3 = points[index - 1], points[index], points[index + 1], points[index + 2]
    t2 = t * t
    w0 = -1.5 * t2 + 2.0 * t - 0.5
    w1 = 4.5 * t2 - 5.0 * t
    w2 = -4.5 * t2 + 4.0 * t + 0.5
    w3 = 1.5 * t2 - t
    return (
        p0[0] * w0 + p1[0] * w1 + p2[0] * w2 + p3[0] * w3,
        p0[1] * w0 + p1[1] * w1 + p2[1] * w2 + p3[1] * w3,
        p0[2] * w0 + p1[2] * w1 + p2[2] * w2 + p3[2] * w3,
    )


def _segment_length(points: list[tuple[float, float, float]], index: int) -> float:
    previous = _catmull_eval(points, index, 0.0)
    total = 0.0
    for step in range(1, 21):
        current = _catmull_eval(points, index, step / 20.0)
        total += math.dist(previous, current)
        previous = current
    return total


def _span_time(
    distance: float, speed: float, accel: float, accelerates: bool, decelerates: bool
) -> int:
    recip_accel = 1.0 / accel
    accel_time = float(recip_accel * speed)
    accel_dist = speed * 0.5 * accel_time

    def ramp_time(d: float) -> float:
        if accel_dist < d:
            return (d - float(accel_dist)) / speed + accel_time
        return math.sqrt(2.0 * d * recip_accel)

    duration = distance / speed
    if accelerates and decelerates:
        duration = 2.0 * ramp_time(distance * 0.5)
    elif accelerates or decelerates:
        duration = ramp_time(distance)
    return int(duration * 1000.0 + 0.5)


def _assign_span(
    frames: list[TransportFrame],
    span_first: int,
    end_frame: int,
    span: dict,
    speed: float,
    accel: float,
    end_dist: float,
    ends_at_stop: bool,
) -> TransportSpan:
    span["decelerates"] = ends_at_stop
    duration = _span_time(
        end_dist - span["start_dist"],
        speed,
        accel,
        span["accelerates"],
        span["decelerates"],
    )
    span["duration_ms"] = duration
    span_obj = TransportSpan(
        start_ms=span["start_ms"],
        duration_ms=duration,
        start_dist=span["start_dist"],
        accelerates=span["accelerates"],
        decelerates=span["decelerates"],
    )
    frames[span_first].span = span_obj
    for frame_index in range(span_first + 1, end_frame):
        target = frames[frame_index].spline_len
        lo = 0
        hi = duration
        while lo < hi:
            mid = (lo + hi) // 2
            distance = span["start_dist"] + span_obj.distance(mid, speed, accel)
            if distance < target:
                lo = mid + 1
            else:
                hi = mid
        frames[frame_index].arrive_ms = frames[frame_index].depart_ms = span["start_ms"] + lo
        frames[frame_index].span = span_obj
    if end_frame != span_first:
        frames[end_frame].arrive_ms = frames[end_frame].depart_ms = span["start_ms"] + duration
    return span_obj


def build_transport_schedule(
    entry: int,
    path_id: int,
    speed: float,
    accel: float,
    path_nodes: tuple[TaxiPathNode, ...],
) -> TransportSchedule | None:
    if not path_nodes or speed <= 0 or accel <= 0:
        return None
    nodes = tuple(sorted(path_nodes, key=lambda node: node.node_index))
    frames: list[TransportFrame] = []
    current_time = 0
    leg_begin = 0
    for leg_end in range(1, len(nodes) + 1):
        if (
            leg_end < len(nodes)
            and nodes[leg_end].map_id == nodes[leg_end - 1].map_id
            and not (nodes[leg_end - 1].action_flag & 1)
        ):
            continue
        if leg_end - leg_begin < 4:
            return None
        leg_nodes = nodes[leg_begin:leg_end]
        points = [(node.x, node.y, node.z) for node in leg_nodes]
        point_count = len(points)
        lengths = [0.0] * (point_count - 1)
        total = 0.0
        for index in range(1, point_count - 2):
            total += float(_segment_length(points, index))
            lengths[index + 1] = total
        leg_length = lengths[point_count - 2]
        leg_first = len(frames)
        for index in range(1, point_count - 1):
            node = leg_nodes[index]
            if index == point_count - 2:
                dx, dy, _dz = _catmull_derivative(points, index - 1, 1.0)
            else:
                dx, dy, _dz = _catmull_derivative(points, index, 0.0)
            orientation = (
                _normalize_angle(math.atan2(dy, dx) + math.pi)
                if abs(dx) > 1e-9 or abs(dy) > 1e-9
                else 0.0
            )
            frames.append(
                TransportFrame(
                    node_index=node.node_index,
                    map_id=node.map_id,
                    x=node.x,
                    y=node.y,
                    z=node.z,
                    action_flag=node.action_flag,
                    delay_seconds=node.delay,
                    orientation=orientation,
                    spline_index=index,
                    spline_len=lengths[index],
                    leg_points=tuple(points),
                    leg_length=leg_length,
                )
            )
        frames[-1].teleport = True
        frames[leg_first].arrive_ms = frames[leg_first].depart_ms = current_time
        span = {
            "start_ms": current_time,
            "duration_ms": 0,
            "start_dist": 0.0,
            "accelerates": False,
            "decelerates": False,
        }
        span_first = leg_first
        for frame_index in range(leg_first, len(frames)):
            frame = frames[frame_index]
            if not frame.action_flag & TRANSPORT_STOP_FLAG:
                continue
            _assign_span(
                frames,
                span_first,
                frame_index,
                span,
                speed,
                accel,
                frame.spline_len,
                True,
            )
            frame.depart_ms = frame.arrive_ms + frame.delay_seconds * 1000
            span = {
                "start_ms": frame.depart_ms,
                "duration_ms": 0,
                "start_dist": frame.spline_len,
                "accelerates": True,
                "decelerates": False,
            }
            span_first = frame_index
        _assign_span(
            frames,
            span_first,
            len(frames) - 1,
            span,
            speed,
            accel,
            leg_length,
            False,
        )
        current_time = span["start_ms"] + span["duration_ms"]
        leg_begin = leg_end
    for index in range(len(frames) - 1):
        frames[index].next_arrive_ms = frames[index + 1].arrive_ms
    if frames:
        frames[-1].next_arrive_ms = frames[-1].depart_ms
    stops = tuple(
        TransportStop(
            node_index=frame.node_index,
            map_id=frame.map_id,
            x=frame.x,
            y=frame.y,
            z=frame.z,
            orientation=frame.orientation,
            arrive_ms=frame.arrive_ms,
            depart_ms=frame.depart_ms,
        )
        for frame in frames
        if frame.action_flag & TRANSPORT_STOP_FLAG
    )
    return TransportSchedule(
        entry=entry,
        path_id=path_id,
        speed=float(speed),
        accel=float(accel),
        period_ms=int(current_time),
        frames=tuple(frames),
        stops=stops,
    )


def _elevator_local_to_world(
    origin: tuple[float, float, float],
    rotation: tuple[float, float, float, float],
    local: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Apply VMaNGOS's type-11 spawn rotation and historical Y sign flip."""
    qx, qy, qz, qw = rotation
    magnitude = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if magnitude <= 1e-12:
        return (origin[0] + local[0], origin[1] + local[1], origin[2] + local[2])
    qx, qy, qz, qw = qx / magnitude, qy / magnitude, qz / magnitude, qw / magnitude
    xx = 2.0 * qx * qx
    xy = 2.0 * qx * qy
    xz = 2.0 * qx * qz
    xw = 2.0 * qx * qw
    yy = 2.0 * qy * qy
    yz = 2.0 * qy * qz
    yw = 2.0 * qy * qw
    zz = 2.0 * qz * qz
    zw = 2.0 * qz * qw
    m00, m01, m02 = 1.0 - yy - zz, xy - zw, xz + yw
    m10, m11, m12 = xy + zw, 1.0 - xx - zz, yz - xw
    m20, m21, m22 = xz - yw, yz + xw, 1.0 - xx - yy
    vx, vy, vz = local
    # G3D's Vector3 * Matrix3 is Matrix3.transpose() * Vector3.
    world_x = vx * m00 + vy * m10 + vz * m20
    world_y = -(vx * m01 + vy * m11 + vz * m21)
    world_z = vx * m02 + vy * m12 + vz * m22
    return origin[0] + world_x, origin[1] + world_y, origin[2] + world_z


def build_elevator_schedule(
    entry: int,
    map_id: int,
    origin: tuple[float, float, float],
    orientation: float,
    rotation: tuple[float, float, float, float],
    animation_nodes: tuple[TransportAnimationNode, ...],
) -> ElevatorTransportSchedule | None:
    if not animation_nodes:
        return None
    by_time = {node.time_ms: node for node in animation_nodes}
    nodes = tuple(sorted(by_time.values(), key=lambda node: node.time_ms))
    period_ms = nodes[-1].time_ms
    if period_ms <= 0:
        return None
    samples = tuple(
        ElevatorAnimationSample(
            node.time_ms, *_elevator_local_to_world(origin, rotation, (node.x, node.y, node.z))
        )
        for node in nodes
    )

    runs: list[tuple[int, int]] = []
    start = 0
    for index in range(1, len(nodes)):
        previous = (nodes[index - 1].x, nodes[index - 1].y, nodes[index - 1].z)
        current = (nodes[index].x, nodes[index].y, nodes[index].z)
        if current != previous:
            runs.append((start, index - 1))
            start = index
    runs.append((start, len(nodes) - 1))

    stops: list[TransportStop] = []

    def add_stop(first_index: int, arrive_ms: int, duration_ms: int) -> None:
        node = nodes[first_index]
        x, y, z = _elevator_local_to_world(origin, rotation, (node.x, node.y, node.z))
        stops.append(
            TransportStop(
                node_index=first_index,
                map_id=map_id,
                x=x,
                y=y,
                z=z,
                orientation=orientation,
                arrive_ms=int(arrive_ms),
                depart_ms=int(arrive_ms + duration_ms),
            )
        )

    first_start, first_end = runs[0]
    last_start, last_end = runs[-1]
    first_pos = (nodes[first_start].x, nodes[first_start].y, nodes[first_start].z)
    last_pos = (nodes[last_start].x, nodes[last_start].y, nodes[last_start].z)
    if first_pos == last_pos and (first_end > first_start or last_end > last_start):
        arrive_ms = nodes[last_start].time_ms
        end_ms = nodes[first_end].time_ms
        add_stop(first_start, arrive_ms, period_ms - arrive_ms + end_ms)
    else:
        if first_end > first_start:
            add_stop(first_start, nodes[first_start].time_ms, nodes[first_end].time_ms)
        if last_end > last_start:
            add_stop(
                last_start,
                nodes[last_start].time_ms,
                nodes[last_end].time_ms - nodes[last_start].time_ms,
            )
    for run_start, run_end in runs[1:-1]:
        if run_end > run_start:
            add_stop(
                run_start,
                nodes[run_start].time_ms,
                nodes[run_end].time_ms - nodes[run_start].time_ms,
            )
    stops.sort(key=lambda stop: stop.arrive_ms)
    return ElevatorTransportSchedule(
        entry=entry,
        map_id=map_id,
        period_ms=period_ms,
        orientation=orientation,
        samples=samples,
        stops=tuple(stops),
    )


def read_transport_animations(path: Path) -> dict[int, tuple[TransportAnimationNode, ...]]:
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    strings_start = 20 + count * size
    if magic != b"WDBC" or fields < 7 or size < 28 or strings_start + string_size != len(data):
        raise ValueError(f"expected a valid {path.name}")
    by_entry: dict[int, list[TransportAnimationNode]] = {}
    for index in range(count):
        row = struct.unpack_from("<7I", data, 20 + index * size)
        node = TransportAnimationNode(
            id=int(row[0]),
            transport_entry=int(row[1]),
            time_ms=int(row[2]),
            x=as_float(row[3]),
            y=as_float(row[4]),
            z=as_float(row[5]),
            movement_id=int(row[6]),
        )
        if node.transport_entry:
            by_entry.setdefault(node.transport_entry, []).append(node)
    return {
        entry: tuple(sorted(nodes, key=lambda node: node.time_ms))
        for entry, nodes in by_entry.items()
    }


def read_taxi_path_nodes(path: Path) -> dict[int, tuple[TaxiPathNode, ...]]:
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    strings_start = 20 + count * size
    if (
        magic != b"WDBC"
        or fields < 9
        or size != fields * 4
        or strings_start + string_size != len(data)
    ):
        raise ValueError(f"expected a valid {path.name}")
    by_path: dict[int, list[TaxiPathNode]] = {}
    for index in range(count):
        row = struct.unpack_from("<IIIIfffII", data, 20 + index * size)
        node = TaxiPathNode(
            id=int(row[0]),
            path_id=int(row[1]),
            node_index=int(row[2]),
            map_id=int(row[3]),
            x=float(row[4]),
            y=float(row[5]),
            z=float(row[6]),
            action_flag=int(row[7]),
            delay=int(row[8]),
        )
        if node.path_id:
            by_path.setdefault(node.path_id, []).append(node)
    return {
        path_id: tuple(sorted(nodes, key=lambda node: node.node_index))
        for path_id, nodes in by_path.items()
    }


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
def _cached_taxi_path_nodes(path: str, mtime_ns: int) -> dict[int, tuple[TaxiPathNode, ...]]:
    del mtime_ns
    try:
        return read_taxi_path_nodes(Path(path))
    except (OSError, ValueError, struct.error):
        return {}


def load_taxi_path_nodes(data_dir: str | None = None) -> dict[int, tuple[TaxiPathNode, ...]]:
    path = _dbc_path("TaxiPathNode.dbc", data_dir)
    if path is None:
        return {}
    resolved = path.resolve()
    try:
        mtime = resolved.stat().st_mtime_ns
    except OSError:
        return {}
    return _cached_taxi_path_nodes(str(resolved), mtime)


@lru_cache(maxsize=4)
def _cached_transport_animations(
    path: str, mtime_ns: int
) -> dict[int, tuple[TransportAnimationNode, ...]]:
    del mtime_ns
    try:
        return read_transport_animations(Path(path))
    except (OSError, ValueError, struct.error):
        return {}


def load_transport_animations(
    data_dir: str | None = None,
) -> dict[int, tuple[TransportAnimationNode, ...]]:
    path = _dbc_path("TransportAnimation.dbc", data_dir)
    if path is None:
        return {}
    resolved = path.resolve()
    try:
        mtime = resolved.stat().st_mtime_ns
    except OSError:
        return {}
    return _cached_transport_animations(str(resolved), mtime)


@lru_cache(maxsize=64)
def _cached_elevator_schedule(
    entry: int,
    map_id: int,
    origin_x: float,
    origin_y: float,
    origin_z: float,
    orientation: float,
    rotation_x: float,
    rotation_y: float,
    rotation_z: float,
    rotation_w: float,
    animation_path: str,
    mtime_ns: int,
) -> ElevatorTransportSchedule | None:
    nodes = _cached_transport_animations(animation_path, mtime_ns).get(entry)
    if not nodes:
        return None
    return build_elevator_schedule(
        entry,
        map_id,
        (origin_x, origin_y, origin_z),
        orientation,
        (rotation_x, rotation_y, rotation_z, rotation_w),
        nodes,
    )


def load_elevator_schedule(
    entry: int,
    map_id: int,
    origin: tuple[float, float, float],
    orientation: float,
    rotation: tuple[float, float, float, float],
    data_dir: str | None = None,
) -> ElevatorTransportSchedule | None:
    path = _dbc_path("TransportAnimation.dbc", data_dir)
    if path is None:
        return None
    resolved = path.resolve()
    try:
        mtime = resolved.stat().st_mtime_ns
    except OSError:
        return None
    return _cached_elevator_schedule(
        entry,
        map_id,
        float(origin[0]),
        float(origin[1]),
        float(origin[2]),
        float(orientation),
        float(rotation[0]),
        float(rotation[1]),
        float(rotation[2]),
        float(rotation[3]),
        str(resolved),
        mtime,
    )


@lru_cache(maxsize=32)
def _cached_transport_schedule(
    entry: int,
    path_id: int,
    speed: float,
    accel: float,
    taxi_path: str,
    mtime_ns: int,
) -> TransportSchedule | None:
    nodes = _cached_taxi_path_nodes(taxi_path, mtime_ns).get(path_id)
    if not nodes:
        return None
    return build_transport_schedule(entry, path_id, speed, accel, nodes)


def load_transport_schedule(
    entry: int,
    path_id: int,
    speed: float,
    accel: float,
    data_dir: str | None = None,
) -> TransportSchedule | None:
    path = _dbc_path("TaxiPathNode.dbc", data_dir)
    if path is None:
        return None
    resolved = path.resolve()
    try:
        mtime = resolved.stat().st_mtime_ns
    except OSError:
        return None
    return _cached_transport_schedule(
        entry, path_id, float(speed), float(accel), str(resolved), mtime
    )


def _transport_world_position(
    state: TransportState, local: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    local_x, local_y, local_z, local_o = local
    cos_o = math.cos(state.orientation)
    sin_o = math.sin(state.orientation)
    return (
        state.x + local_x * cos_o - local_y * sin_o,
        state.y + local_y * cos_o + local_x * sin_o,
        state.z + local_z,
        _normalize_angle(state.orientation + local_o),
    )


def _transport_local_offset(
    state: TransportState, world: Position
) -> tuple[float, float, float, float]:
    dx = world.x - state.x
    dy = world.y - state.y
    dz = world.z - state.z
    cos_o = math.cos(state.orientation)
    sin_o = math.sin(state.orientation)
    return (
        dx * cos_o + dy * sin_o,
        dy * cos_o - dx * sin_o,
        dz,
        _normalize_angle(world.orientation - state.orientation),
    )


class TransportMixin:
    def _init_transports(self) -> None:
        self._transport: dict | None = None
        self._transport_task: asyncio.Task | None = None
        self._transport_cache: list[dict] = []
        self._observed_transports: set[tuple[int, int, int]] = set()
        self._pending_transport_transfer: dict | None = None

    def _reset_transport_observations(self) -> None:
        self._stop_transport_task()
        self._transport = None
        self._transport_cache = []
        self._observed_transports.clear()
        self._pending_transport_transfer = None

    def _stop_transport_task(self) -> None:
        task = self._transport_task
        self._transport_task = None
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _transport_rotation(obj) -> tuple[float, float, float, float]:
        rotation_fields = [
            obj.fields.get(int(F.GAME_OBJECT_ROTATION) + offset, 0) for offset in range(4)
        ]
        rotation = tuple(as_float(int(value)) for value in rotation_fields)
        if any(abs(component) > 1e-12 for component in rotation):
            return rotation
        orientation = obj.position.orientation if obj.position is not None else 0.0
        return (0.0, 0.0, math.sin(orientation / 2.0), math.cos(orientation / 2.0))

    def _transport_schedule(self, obj, info: dict | None) -> TransportScheduleLike | None:
        transport_type = info.get("type") if info else obj.gameobject_type
        if transport_type == TRANSPORT_GAMEOBJECT_TYPE:
            if not info:
                return None
            raw_data = info.get("raw_data") or []
            if len(raw_data) < 3:
                return None
            path_id, speed, accel = int(raw_data[0]), float(raw_data[1]), float(raw_data[2])
            if path_id <= 0 or speed <= 0 or accel <= 0:
                return None
            return load_transport_schedule(obj.entry, path_id, speed, accel, self.settings.data_dir)
        if transport_type == ELEVATOR_TRANSPORT_GAMEOBJECT_TYPE:
            if self.map_id is None or obj.position is None:
                return None
            position = obj.position
            return load_elevator_schedule(
                obj.entry,
                self.map_id,
                (position.x, position.y, position.z),
                position.orientation,
                self._transport_rotation(obj),
                self.settings.data_dir,
            )
        return None

    @staticmethod
    def _transport_phase(obj, schedule: TransportScheduleLike) -> float | None:
        if obj.transport_progress_ms is None or obj.transport_progress_at is None:
            return None
        return schedule.phase_at(obj.transport_progress_ms, obj.transport_progress_at)

    def _transport_payload(
        self,
        guid: int,
        entry: int,
        name: str,
        schedule: TransportScheduleLike,
        phase_ms: float,
        *,
        local: tuple[float, float, float, float] | None = None,
    ) -> dict | None:
        state = schedule.state_at_phase(phase_ms)
        if state is None:
            return None
        world = (
            _transport_world_position(state, local)
            if local is not None
            else (state.x, state.y, state.z, state.orientation)
        )
        return {
            "transport": guid_text(guid),
            "entry": entry,
            "name": name or "",
            "map_id": state.map_id,
            "position": {
                "x": round(world[0], 2),
                "y": round(world[1], 2),
                "z": round(world[2], 2),
            },
            "orientation": round(world[3], 3),
            "transport_position": {
                "x": round(state.x, 2),
                "y": round(state.y, 2),
                "z": round(state.z, 2),
            },
            "transport_orientation": round(state.orientation, 3),
            "phase_ms": round(state.phase_ms, 1),
            "period_ms": schedule.period_ms,
            "transport_type": "elevator"
            if isinstance(schedule, ElevatorTransportSchedule)
            else "ship",
            "stopped": state.stopped,
            "node_index": state.node_index,
            "next_stop": schedule.next_stop(state.phase_ms),
            "next_local_stop": schedule.next_stop(state.phase_ms, self.map_id),
        }

    async def observe_transports(self) -> list[dict]:
        """Return moving transports currently present in the client's world."""
        result = []
        for obj in tuple(self.objects.objects.values()):
            if obj.kind != "gameobject" or obj.gameobject_type not in TRANSPORT_GAMEOBJECT_TYPES:
                continue
            info = await self._ensure_gameobject_info(obj.entry, obj.guid)
            if self.objects.get(obj.guid) is not obj:
                continue
            schedule = self._transport_schedule(obj, info)
            if schedule is None:
                continue
            phase = self._transport_phase(obj, schedule)
            if phase is None:
                continue
            payload = self._transport_payload(obj.guid, obj.entry, obj.name or "", schedule, phase)
            if payload is None:
                continue
            result.append(payload)
            key = (obj.guid, obj.entry, schedule.period_ms)
            if key not in self._observed_transports:
                self._observed_transports.add(key)
                self.journal.record(
                    "transport_observed",
                    **{
                        key: value
                        for key, value in payload.items()
                        if key not in ("next_stop", "next_local_stop")
                    },
                    source="gameobject_update",
                )
            self._travel_on_transport_observed(payload)
        result.sort(key=lambda row: row["transport"])
        self._transport_cache = result
        return result

    def cached_transports(self) -> list[dict]:
        return copy.deepcopy(
            [
                row
                for row in self._transport_cache
                if self.objects.get(int(row["transport"], 16)) is not None
            ]
        )

    async def transport_status(self, guid: int) -> dict | None:
        if self._transport and self._transport["guid"] == guid:
            return self.transport_ride_summary()
        obj = self.objects.get(guid)
        if (
            obj is None
            or obj.kind != "gameobject"
            or obj.gameobject_type not in TRANSPORT_GAMEOBJECT_TYPES
        ):
            return None
        info = await self._ensure_gameobject_info(obj.entry, guid)
        schedule = self._transport_schedule(obj, info)
        if schedule is None:
            return None
        phase = self._transport_phase(obj, schedule)
        if phase is None:
            return None
        return self._transport_payload(guid, obj.entry, obj.name or "", schedule, phase)

    async def transport_point(
        self,
        guid: int,
        local_x: float = 0.0,
        local_y: float = 0.0,
        local_z: float = 0.0,
        local_orientation: float = 0.0,
    ) -> dict | None:
        """Convert a point in a transport's local frame to its current world position."""
        if self._transport and self._transport["guid"] == guid:
            schedule = self._transport["schedule"]
            phase = self._ride_phase()
            state = schedule.state_at_phase(phase)
        else:
            obj = self.objects.get(guid)
            if (
                obj is None
                or obj.kind != "gameobject"
                or obj.gameobject_type not in TRANSPORT_GAMEOBJECT_TYPES
            ):
                return None
            info = await self._ensure_gameobject_info(obj.entry, guid)
            schedule = self._transport_schedule(obj, info)
            if schedule is None:
                return None
            phase = self._transport_phase(obj, schedule)
            if phase is None:
                return None
            state = schedule.state_at_phase(phase)
        if state is None:
            return None
        world = _transport_world_position(state, (local_x, local_y, local_z, local_orientation))
        return {
            "transport": guid_text(guid),
            "map_id": state.map_id,
            "position": {
                "x": round(world[0], 2),
                "y": round(world[1], 2),
                "z": round(world[2], 2),
            },
            "orientation": round(world[3], 3),
            "phase_ms": round(state.phase_ms, 1),
            "stopped": state.stopped,
        }

    async def wait_for_transport_stop(
        self,
        entry: int | str,
        *,
        map_id: int | None = None,
        after_node: int | None = None,
        max_distance: float | None = None,
        timeout: float = 600.0,
    ) -> dict:
        """Wait for an entry, observed name, or GUID to stop on the requested map."""
        number = numeric_reference(entry)
        name = entry.strip().casefold() if number is None and isinstance(entry, str) else None

        def eligible(row):
            if not row["stopped"] or (map_id is not None and row["map_id"] != map_id):
                return False
            if after_node is not None and row.get("node_index") == after_node:
                return False
            if max_distance is not None:
                point = row.get("transport_position") or row["position"]
                if (
                    self.position is None
                    or self.position.distance_to(Position(point["x"], point["y"], point["z"]))
                    > max_distance
                ):
                    return False
            return True

        deadline = time.monotonic() + max(1.0, timeout)
        last_error = "timeout"
        while time.monotonic() < deadline:
            summary = self.transport_ride_summary()
            if (
                summary is not None
                and eligible(summary)
                and (
                    summary["entry"] == number
                    or name in {summary["name"].casefold(), summary["transport"].casefold()}
                )
            ):
                return {"result": "stopped", **summary}
            transports = await self.observe_transports()
            candidates = [row for row in transports if eligible(row)]
            if name is None:
                candidates = [row for row in candidates if row["entry"] == number]
            else:
                named = ranked_name_matches(name, ((row["name"],) for row in candidates))
                if name.startswith("0x"):
                    named = [
                        index
                        for index, row in enumerate(candidates)
                        if row["transport"].casefold() == name
                    ]
                candidates = [candidates[index] for index in named]
            if len(candidates) > 1:
                return self._failure("wait_for_transport_stop", "ambiguous_transport", entry=entry)
            if candidates:
                return {"result": "stopped", **candidates[0]}
            if not transports:
                last_error = "no_transports"
            await asyncio.sleep(0.5)
        return self._failure("wait_for_transport_stop", last_error, entry=entry, map_id=map_id)

    def _ride_phase(self, now: float | None = None) -> float:
        assert self._transport is not None
        ride = self._transport
        return ride["schedule"].phase_at(ride["phase_ms"], ride["phase_at"], now)

    def _sync_transport_position(self) -> None:
        if self._transport is None:
            return
        ride = self._transport
        schedule = ride.get("schedule")
        if schedule is None:
            return
        state = schedule.state_at_phase(self._ride_phase())
        if state is None:
            return
        if self.map_id is None or state.map_id != self.map_id:
            return
        x, y, z, orientation = _transport_world_position(state, ride["local"])
        self.position = Position(x, y, z, orientation)

    def transport_ride_summary(self) -> dict | None:
        if self._transport is None:
            return None
        ride = self._transport
        phase = self._ride_phase()
        payload = self._transport_payload(
            ride["guid"],
            ride["entry"],
            ride["name"],
            ride["schedule"],
            phase,
            local=ride["local"],
        )
        if payload is None:
            return None
        payload["boarded_at_node"] = ride.get("boarded_at_node")
        payload["last_stop_node"] = ride.get("last_stop_node")
        payload["local_position"] = {
            "x": round(ride["local"][0], 2),
            "y": round(ride["local"][1], 2),
            "z": round(ride["local"][2], 2),
            "o": round(ride["local"][3], 3),
        }
        return payload

    async def board_transport(self, guid: int) -> dict:
        async with self._actions:
            if self._transport is not None:
                return self._failure(
                    "board_transport",
                    "already_on_transport",
                    transport=guid_text(self._transport["guid"]),
                )
            obj = self.objects.get(guid)
            if (
                obj is None
                or obj.kind != "gameobject"
                or obj.gameobject_type not in TRANSPORT_GAMEOBJECT_TYPES
            ):
                return self._failure(
                    "board_transport", "transport_not_visible", transport=guid_text(guid)
                )
            info = await self._ensure_gameobject_info(obj.entry, guid)
            schedule = self._transport_schedule(obj, info)
            if schedule is None:
                return self._failure(
                    "board_transport", "missing_transport_path", transport=guid_text(guid)
                )
            phase = self._transport_phase(obj, schedule)
            if phase is None:
                return self._failure(
                    "board_transport", "missing_transport_time", transport=guid_text(guid)
                )
            state = schedule.state_at_phase(phase)
            if state is None:
                return self._failure(
                    "board_transport", "no_transport_position", transport=guid_text(guid)
                )
            if self.conn is None:
                return self._failure("board_transport", "not_connected")
            if self.map_id is None or self.position is None:
                return self._failure("board_transport", "no_position")
            if state.map_id != self.map_id:
                return self._failure(
                    "board_transport",
                    "transport_on_other_map",
                    transport=guid_text(guid),
                    transport_map=state.map_id,
                )
            if not state.stopped:
                return self._failure(
                    "board_transport",
                    "transport_moving",
                    transport=guid_text(guid),
                    next_stop=schedule.next_stop(phase),
                )
            distance = self.position.distance_to(Position(state.x, state.y, state.z))
            if distance > TRANSPORT_PASSENGER_RANGE:
                return self._failure(
                    "board_transport",
                    "transport_out_of_range",
                    transport=guid_text(guid),
                    distance_yards=round(distance, 1),
                )
            local = _transport_local_offset(state, self.position)
            self._transport = {
                "guid": guid,
                "entry": obj.entry,
                "name": obj.name or "",
                "schedule": schedule,
                "phase_ms": phase,
                "phase_at": time.monotonic(),
                "local": local,
                "map_id": state.map_id,
                "last_stopped": True,
                "boarded_at_node": state.node_index,
                "last_stop_node": state.node_index,
            }
            self._sync_transport_position()
            body = self._movement(packets.MOVEFLAG_NONE)
            self.conn.send(packets.MSG_MOVE_HEARTBEAT, body)
            await self.conn.drain()
            self._stop_transport_task()
            self._transport_task = asyncio.create_task(
                self._transport_loop(), name="transport-ride"
            )
            result = {
                "result": "boarded",
                "transport": guid_text(guid),
                "entry": obj.entry,
                "name": obj.name or "",
                "map_id": state.map_id,
                "position": self.position.rounded() if self.position else None,
                "local_position": {
                    "x": round(local[0], 2),
                    "y": round(local[1], 2),
                    "z": round(local[2], 2),
                    "o": round(local[3], 3),
                },
                "phase_ms": round(phase, 1),
                "period_ms": schedule.period_ms,
            }
            self.journal.record(
                "transport_boarded", **{k: v for k, v in result.items() if k != "result"}
            )
            return result

    async def leave_transport(self) -> dict:
        async with self._actions:
            if self._transport is None:
                return self._failure("leave_transport", "not_on_transport")
            ride = self._transport
            state = ride["schedule"].state_at_phase(self._ride_phase())
            if state is None:
                return self._failure("leave_transport", "no_transport_position")
            if self.map_id is not None and state.map_id != self.map_id:
                return self._failure("leave_transport", "transport_on_other_map")
            if not state.stopped:
                return self._failure(
                    "leave_transport",
                    "transport_moving",
                    next_stop=ride["schedule"].next_stop(state.phase_ms),
                )
            if self.conn is None:
                return self._failure("leave_transport", "not_connected")
            x, y, z, orientation = _transport_world_position(state, ride["local"])
            self._stop_transport_task()
            self._transport = None
            self.position = Position(x, y, z, orientation)
            body = self._movement(packets.MOVEFLAG_NONE)
            self.conn.send(packets.MSG_MOVE_HEARTBEAT, body)
            await self.conn.drain()
            result = {
                "result": "left",
                "transport": guid_text(ride["guid"]),
                "entry": ride["entry"],
                "name": ride["name"],
                "map_id": self.map_id,
                "position": self.position.rounded(),
            }
            if location := self.current_location():
                result["location"] = location
            self.journal.record(
                "transport_left", **{k: v for k, v in result.items() if k != "result"}
            )
            return result

    async def _transport_loop(self) -> None:
        try:
            next_heartbeat = time.monotonic() + TRANSPORT_HEARTBEAT_INTERVAL_S
            while self._transport is not None and not self.closed.is_set():
                ride = self._transport
                if ride is None:
                    return
                state = ride["schedule"].state_at_phase(self._ride_phase())
                if state is None:
                    return
                if self.map_id is not None and state.map_id == self.map_id:
                    self._sync_transport_position()
                    was_stopped = ride["last_stopped"]
                    if state.stopped and not was_stopped:
                        stop = next(
                            (
                                item
                                for item in ride["schedule"].stops
                                if item.node_index == state.node_index
                            ),
                            None,
                        )
                        self.journal.record(
                            "transport_stopped",
                            transport=guid_text(ride["guid"]),
                            entry=ride["entry"],
                            map_id=state.map_id,
                            position=self.position.rounded() if self.position else None,
                            node_index=state.node_index,
                            arrive_ms=stop.arrive_ms if stop else None,
                            depart_ms=stop.depart_ms if stop else None,
                        )
                        departed_at = ride.get("travel_departed_at")
                        elapsed_seconds = (
                            max(0.0, time.time() - departed_at) if departed_at is not None else None
                        )
                        self._travel_on_transport_stopped(
                            ride.get("travel_connection_id"),
                            ride,
                            state,
                            elapsed_seconds,
                        )
                        ride["travel_connection_id"] = None
                        ride["travel_departed_at"] = None
                    elif was_stopped and not state.stopped:
                        self.journal.record(
                            "transport_departed",
                            transport=guid_text(ride["guid"]),
                            entry=ride["entry"],
                            map_id=state.map_id,
                            position=self.position.rounded() if self.position else None,
                            node_index=state.node_index,
                        )
                        ride["travel_departed_at"] = time.time()
                        ride["travel_connection_id"] = self._travel_on_transport_departed(
                            ride, state, ride["schedule"]
                        )
                    ride["last_stopped"] = state.stopped
                    ride["last_stop_node"] = state.node_index
                    now = time.monotonic()
                    if self.conn is not None and now >= next_heartbeat:
                        # A real client keeps reporting its deck-relative position
                        # while riding. The server applies the transport transform
                        # and relays that movement to nearby observers, so omitting
                        # these heartbeats leaves other clients seeing a stale dock
                        # position until the passenger leaves.
                        self.conn.send(
                            packets.MSG_MOVE_HEARTBEAT,
                            self._movement(packets.MOVEFLAG_NONE),
                        )
                        await self.conn.drain()
                        next_heartbeat = now + TRANSPORT_HEARTBEAT_INTERVAL_S
                else:
                    next_heartbeat = time.monotonic() + TRANSPORT_HEARTBEAT_INTERVAL_S
                await asyncio.sleep(TRANSPORT_POLL_INTERVAL_S)
        except asyncio.CancelledError:
            return

    def _on_SMSG_TRANSFER_PENDING(self, m) -> None:
        transport = int(m.transport) if m.transport is not None else None
        transport_map = int(m.transport_map.value) if m.transport_map is not None else None
        self._pending_transport_transfer = (
            {
                "map_id": int(m.map.value),
                "transport": transport,
                "transport_map": transport_map,
            }
            if transport is not None
            else None
        )
        self.journal.record(
            "transfer_pending",
            map=int(m.map.value),
            transport=transport,
            transport_map=transport_map,
        )
