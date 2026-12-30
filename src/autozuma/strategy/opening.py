"""Visually acknowledge a setup or opening before firing a second shot."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from autozuma.core.models import LevelRuntimeAssets, Point, TargetCandidate, WorldState
from autozuma.strategy.chain import adjacent
from autozuma.strategy.targets import ELIM_TARGET, PAIR_TARGET
from autozuma.vision.colors import UNKNOWN_COLOR


@dataclass(frozen=True, slots=True)
class PendingShot:
    target: TargetCandidate
    color: str
    fired: float
    contact: float
    acknowledged: bool = False

    def observe(self, world: WorldState, now: float) -> PendingShot | None:
        # A click during reload can be ignored. Only trust a new visible
        # reload shortly after a shot, and expire at the expected impact.
        elapsed = now - self.fired
        if elapsed < 0 or now > self.contact + 0.09 or elapsed > 0.55:
            return None
        if self.acknowledged:
            return self
        if elapsed > 0.185:
            return None
        if (
            elapsed >= 0.055
            and world.launcher.current_ball == UNKNOWN_COLOR
            and (world.launcher.confidence or 0.0) >= 0.74
        ):
            return replace(self, acknowledged=True)
        return self

    def matching_group(
        self, world: WorldState, level: LevelRuntimeAssets, now: float
    ) -> int | None:
        if not self.acknowledged or now < self.fired + 0.19 or now > self.contact + 0.09:
            return None
        target = self.target
        setup = target.target_type == PAIR_TARGET
        if setup and now > self.contact + 0.025:
            return None
        track = next((t for t in level.geometry.tracks if t.track_id == target.track_id), None)
        if track is None or target.cluster_start_idx is None or target.cluster_end_idx is None:
            return None
        arc = track.cumulative_distances
        if not 0 <= target.cluster_start_idx <= target.cluster_end_idx < len(arc):
            return None
        frog = level.topology.frog_pivot
        dx, dy = target.x - frog.x, target.y - frog.y
        distance = math.hypot(dx, dy)
        if distance < 60:
            return None
        for i, group in enumerate(world.clusters):
            if (
                group.track_id == target.track_id
                and group.visibility_region == target.visibility_region
                and (group.size == 1 if setup else group.size >= 2)
                and group.color == self.color
                and 0 <= group.start_idx <= group.end_idx < len(arc)
                and abs(arc[group.start_idx] - arc[target.cluster_start_idx]) <= 23
                and abs(arc[group.end_idx] - arc[target.cluster_end_idx]) <= 23
                and any(_on_ray(frog, e.x, e.y, dx, dy, distance) for e in group.entities)
            ):
                return i
        return None


def forecast_push(
    shot: PendingShot | None,
    center: int | None,
    world: WorldState,
    level: LevelRuntimeAssets,
    now: float,
) -> dict[int, float]:
    """Estimate how much of a ball pitch a pending insertion can displace.

    The forward segment is pushed toward the skull. An immediate pop may
    release that pressure, and a rollback or gap breaks the prediction.
    """
    if not shot or not shot.acknowledged or center is None or now > shot.contact + 0.025:
        return {}
    shift = {PAIR_TARGET: 15.0, ELIM_TARGET: 7.0}.get(shot.target.target_type)
    if shift is None:
        return {}
    groups = world.clusters
    track = next((t for t in level.geometry.tracks if t.track_id == groups[center].track_id), None)
    if track is None:
        return {}
    arc = track.cumulative_distances
    pushes = {}
    for i in range(center + 1, len(groups)):
        if (
            not adjacent(groups[i - 1], groups[i], track)
            or arc[groups[i].start_idx] - arc[groups[center].end_idx] > 440
        ):
            break
        pushes[i] = shift
    return pushes


def _on_ray(frog: Point, x: float, y: float, dx: float, dy: float, distance: float) -> bool:
    x, y = x - frog.x, y - frog.y
    return abs(x * dy - y * dx) < 24 * distance and abs(math.hypot(x, y) - distance) < 44
