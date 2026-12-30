"""Short, observation-only velocity estimates along visible track sections."""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from statistics import median

import numpy as np

from autozuma.core.models import (
    BallEntity,
    LevelRuntimeAssets,
    Point,
    TargetCandidate,
    TrackGeometry,
)
from autozuma.vision.bursts import has_burst_texture
from autozuma.vision.clusters import MAX_CLUSTER_GAP_PX
from autozuma.vision.colors import UNKNOWN_COLOR

_RELEASE_DELAY = 0.040
_RELEASE_OFFSET = 9.0


def contact_delay(distance: float, speed: float) -> float:
    """First contact one diameter before the target center.

    Video tracks at 640x480 fit 600*t - 15 for normal shots and
    1500*t - 51 with the beam. Both share a release offset and latency.
    """
    return max(0.0, _RELEASE_DELAY + (distance - 32.0 - _RELEASE_OFFSET) / max(1.0, speed))


@dataclass(frozen=True, slots=True)
class TrackMotion:
    time: float
    entities: tuple[BallEntity, ...]
    speeds: tuple[float | None, ...]
    fast_samples: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Flight:
    """One shot and the run it could clear after contact."""

    fired: float
    color: str
    aim: Point
    speed: float
    clearing: TargetCandidate | None = None


def exclude_bursts(
    frame: np.ndarray,
    entities: tuple[BallEntity, ...],
    flights: tuple[Flight, ...],
    level: LevelRuntimeAssets,
    now: float,
) -> tuple[BallEntity, ...]:
    """Reject debris only at a predicted clear, with independent image evidence."""
    frog = level.topology.frog_pivot
    for shot in flights:
        target = shot.clearing
        if target is None or target.cluster_start_idx is None or target.cluster_end_idx is None:
            continue
        distance = math.hypot(frog.x - shot.aim.x, frog.y - shot.aim.y)
        age = now - shot.fired - contact_delay(distance, shot.speed)
        if not 0.145 <= age <= 0.56:
            continue
        track = next((t for t in level.geometry.tracks if t.track_id == target.track_id), None)
        if track is None:
            continue
        arc = track.cumulative_distances
        if not 0 <= target.cluster_start_idx <= target.cluster_end_idx < len(arc):
            continue
        low = arc[target.cluster_start_idx] - 45
        high = arc[target.cluster_end_idx] + 45
        for i in range(len(entities) - 1, -1, -1):
            e = entities[i]
            if (
                e.track_id == track.track_id
                and e.color == shot.color
                and e.visibility_region == target.visibility_region
                and 0 <= e.track_idx < len(arc)
                and low <= arc[e.track_idx] <= high
                and has_burst_texture(frame, e.x, e.y, e.color)
            ):
                entities = entities[:i] + entities[i + 1 :]
    return entities


def exclude_projectiles(
    entities: tuple[BallEntity, ...],
    previous: TrackMotion | None,
    frog: Point,
    flights: tuple[Flight, ...],
    now: float,
) -> tuple[BallEntity, ...]:
    """Reject our own flying marble as it crosses an otherwise empty track.

    A previously established track ball, or any ball at the intended impact,
    always takes precedence over the predicted flight. Never mask a whole ray.
    """
    if previous is None or not 0.0 < now - previous.time < 0.18:
        return entities
    for shot in flights:
        # Measured center position at 640x480 includes input and display lag.
        distance = shot.speed * (now - shot.fired - _RELEASE_DELAY) + _RELEASE_OFFSET
        dx, dy = shot.aim.x - frog.x, shot.aim.y - frog.y
        length = math.hypot(dx, dy)
        if not 50 < distance < length - 24:
            continue
        x, y = frog.x + dx * distance / length, frog.y + dy * distance / length
        for i, e in enumerate(entities):
            if e.color != shot.color or abs(e.x - x) > 14 or math.hypot(e.x - x, e.y - y) > 14:
                continue
            if math.hypot(e.x - shot.aim.x, e.y - shot.aim.y) < 30:
                continue
            if any(
                p.track_id == e.track_id
                and p.visibility_region == e.visibility_region
                and p.color == e.color
                and math.hypot(p.x - e.x, p.y - e.y) <= 14
                for p in previous.entities
            ):
                continue
            entities = entities[:i] + entities[i + 1 :]
            break
    return entities


def _match(
    history: TrackMotion,
    track: TrackGeometry,
    entity: BallEntity,
    limit: float,
) -> tuple[float, float | None, int] | None:
    """Find a unique predecessor within less than half a typical ball pitch."""
    distances = track.cumulative_distances
    s = distances[entity.track_idx]
    match = None
    for i, prior in enumerate(history.entities):
        if (
            prior.track_id == entity.track_id
            and prior.visibility_region == entity.visibility_region
            and prior.color == entity.color
            and 0 <= prior.track_idx < len(distances)
        ):
            shift = s - distances[prior.track_idx]
            if abs(shift) <= limit:
                if match is not None:
                    return None
                match = (
                    shift,
                    history.speeds[i],
                    history.fast_samples[i] if history.fast_samples else 0,
                )
    return match


def observe_motion(
    previous: TrackMotion | None,
    level: LevelRuntimeAssets,
    entities: tuple[BallEntity, ...],
    current_time: float,
) -> TrackMotion:
    """Suppress sub-pixel frame noise; forget estimates after a gap in the recording."""
    dt = current_time - previous.time if previous is not None else 0.0
    if not entities or previous is None or dt < 0.0 or dt > 0.18:
        return TrackMotion(current_time, entities, (None,) * len(entities))
    if dt < 0.085:
        return previous

    tracks = {t.track_id: t for t in level.geometry.tracks}
    positions: list[float] = []
    matches: list[tuple[float, float | None, int] | None] = []
    for entity in entities:
        track = tracks.get(entity.track_id)
        if (
            track is None
            or entity.color == UNKNOWN_COLOR
            or not 0 <= entity.track_idx < len(track.cumulative_distances)
        ):
            positions.append(float("nan"))
            matches.append(None)
            continue
        positions.append(track.cumulative_distances[entity.track_idx])
        matches.append(_match(previous, track, entity, 13.0))

    speeds: list[float | None] = []
    fast_samples = [0] * len(entities)
    for index, entity in enumerate(entities):
        local: list[float] = []
        prior = matches[index]
        if prior is not None:
            local.append(prior[0])
        for direction in (-1, 1):
            for offset in (1, 2, 3):
                i = index + direction * offset
                if (
                    not 0 <= i < len(entities)
                    or entities[i].track_id != entity.track_id
                    or entities[i].visibility_region != entity.visibility_region
                    or not abs(positions[i] - positions[i - direction]) < MAX_CLUSTER_GAP_PX
                ):
                    break
                if matches[i] is not None:
                    local.append(matches[i][0])
        if not local or (len(local) < 3 and prior is None):
            speeds.append(None)
            continue
        shift = median(local)
        # A stationary last ball should not receive the fallback lead for a
        # moving train. For short groups require the ball's own predecessor.
        if len(local) == 1:
            shift = 0.0 if abs(shift) < 2.25 else shift * 0.60
        if len(local) == 2 and abs(local[0] - local[1]) > 3:
            speeds.append(None)
            continue
        # Reject mixed motion during cascade/rollback transitions.
        if len(local) >= 3 and sum(abs(other - shift) <= 5.0 for other in local) < 3:
            speeds.append(None)
            continue
        speed = shift / dt
        if prior is not None and prior[1] is not None and abs(speed - prior[1]) < 65:
            speed = speed * 0.6 + prior[1] * 0.4
        # A single fast sample often represents an insertion or recoil. Carry
        # evidence only along the same unambiguously matched ball.
        if prior is not None:
            if speed >= 40:
                fast_samples[index] = min(3, max(0, prior[2]) + 1)
            elif speed <= -50:
                fast_samples[index] = max(-3, min(0, prior[2]) - 1)
        speeds.append(max(-90.0, min(90.0, speed)))
    return TrackMotion(current_time, entities, tuple(speeds), tuple(fast_samples))


def project_ball(
    entity: BallEntity,
    track: TrackGeometry,
    motion: TrackMotion | None,
    flight_time: float,
    fallback_speed: float,
    push: float = 0.0,
) -> tuple[float, float]:
    """Estimate center at first contact without crossing a tunnel or inventing colors."""
    positions = track.cumulative_distances
    index = entity.track_idx
    if not 0 <= index < len(positions) or len(track.points) != len(positions):
        return entity.x, entity.y
    velocity = fallback_speed
    streak = 0
    if motion is not None:
        match = _match(motion, track, entity, 13.0)
        if match and match[1] is not None:
            velocity = match[1]
            streak = match[2]
    # Local recoil usually stops well before contact. Keep the full estimate
    # for the sustained fast reversal produced by a backwards power-up.
    if -74 < velocity < -4:
        velocity *= 0.26
    if abs(velocity) < 5:
        velocity = 0.0
    # Allow a longer lead on the fast front of a train. Keep the bound
    # below one pitch since an intervening explosion can stop it abruptly.
    forward = 25.0 if velocity >= 40 else 20.0
    if streak >= 2 and velocity >= 50:
        forward = 31.0
    reverse = 27.0 if streak <= -3 and velocity <= -78 else 17.0
    lead = max(-reverse, min(forward, velocity * flight_time))
    if velocity >= -5:
        lead += push
    target_s = positions[index] + lead
    projected = min(len(positions) - 1, bisect_left(positions, target_s))
    if projected > 0 and abs(positions[projected - 1] - target_s) < abs(
        positions[projected] - target_s
    ):
        projected -= 1
    regions = track.visibility_region_ids
    if len(regions) == len(positions) and regions[projected] != entity.visibility_region:
        return entity.x, entity.y
    base, future = track.points[index], track.points[projected]
    # Preserve the camera's lateral offset from the ideal spline.
    return entity.x + future.x - base.x, entity.y + future.y - base.y
