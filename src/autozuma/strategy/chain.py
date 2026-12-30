"""Visible, ordered ball groups shared by target evaluation and shot locks."""

from __future__ import annotations

from dataclasses import dataclass

from autozuma.core.models import Cluster, TrackGeometry
from autozuma.vision.clusters import MAX_CLUSTER_GAP_PX, MAX_CLUSTER_TRACK_IDX_GAP
from autozuma.vision.colors import UNKNOWN_COLOR


def adjacent(left: Cluster, right: Cluster, track: TrackGeometry | None = None) -> bool:
    if (
        left.track_id != right.track_id
        or left.visibility_region < 0
        or left.visibility_region != right.visibility_region
        or left.color == UNKNOWN_COLOR
        or right.color == UNKNOWN_COLOR
        or right.start_idx < left.end_idx
    ):
        return False
    if track is None:
        return right.start_idx - left.end_idx < MAX_CLUSTER_TRACK_IDX_GAP
    distances = track.cumulative_distances
    return (
        left.track_id == track.track_id
        and 0 <= left.end_idx <= right.start_idx < len(distances)
        and distances[right.start_idx] - distances[left.end_idx] < MAX_CLUSTER_GAP_PX
    )


@dataclass(frozen=True, slots=True)
class Cascade:
    """Net board change, excluding the projectile itself.

    Equal singletons that meet after the last pop form a new pair. They do
    not count as a clear until another matching shot is actually available.
    """

    removed: int
    depth: int
    pair_color: str | None


def cascade(
    groups: tuple[Cluster, ...],
    center: int,
    track: TrackGeometry | None = None,
    *,
    added_at: int | None = None,
) -> Cascade:
    """Insert into center and resolve adjacent explosions up to a barrier.

    added_at models one preceding setup shot while leaving observations intact.
    """
    count = groups[center].size + int(center == added_at)
    if count < 2:
        return Cascade(0, 0, None)
    depth = 0
    left, right = center - 1, center + 1
    while left >= 0 and right < len(groups):
        a, b = groups[left], groups[right]
        if (
            a.color != b.color
            or not adjacent(a, groups[left + 1], track)
            or not adjacent(groups[right - 1], b, track)
        ):
            break
        size = a.size + b.size + int(added_at in (left, right))
        if size < 3:
            return Cascade(count, depth, a.color)
        count += size
        depth += 1
        left -= 1
        right += 1
    return Cascade(count, depth, None)
