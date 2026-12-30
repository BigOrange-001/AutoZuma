"""Build dense geometry from decoded level topology control points."""

from __future__ import annotations

import math
from itertools import pairwise

from autozuma.core.models import (
    LevelGeometry,
    LevelTopology,
    Point,
    TrackControlPoint,
    TrackGeometry,
)

OCCLUDED_CONTROL_POINT_FLAG = 1
OCCLUDED_VISIBILITY_REGION = -1


def centripetal_catmull_rom(
    p0: Point,
    p1: Point,
    p2: Point,
    p3: Point,
    samples: int = 100,
) -> tuple[Point, ...]:
    """Interpolate a Catmull-Rom segment from p1 to p2."""

    if samples < 2:
        raise ValueError("samples must be at least 2")

    t0 = 0.0
    t1 = _next_t(t0, p0, p1)
    t2 = _next_t(t1, p1, p2)
    t3 = _next_t(t2, p2, p3)

    return tuple(
        _catmull_rom_point(p0, p1, p2, p3, t0, t1, t2, t3, t) for t in _linspace(t1, t2, samples)
    )


def _clamped_tangents(nodes: tuple[TrackControlPoint, ...]) -> list[Point]:
    """Uniform cubic spline through the nodes with zero velocity at both ends."""
    # C2 continuity gives D[i-1] + 4*D[i] + D[i+1] = 3*(P[i+1] - P[i-1]).
    # Solve the tridiagonal system for both coordinates in two linear passes.
    slopes = [Point(0, 0)] * len(nodes)
    upper = [0.0] * len(nodes)
    for i in range(1, len(nodes) - 1):
        upper[i] = 1.0 / (4.0 - upper[i - 1])
        before, after = nodes[i - 1], nodes[i + 1]
        slopes[i] = Point(
            (3 * (after.x - before.x) - slopes[i - 1].x) * upper[i],
            (3 * (after.y - before.y) - slopes[i - 1].y) * upper[i],
        )
    for i in range(len(nodes) - 2, 0, -1):
        slopes[i] = Point(
            slopes[i].x - upper[i] * slopes[i + 1].x,
            slopes[i].y - upper[i] * slopes[i + 1].y,
        )
    return slopes


def _hermite_segment(
    start: Point, end: Point, u: Point, v: Point, samples: int
) -> tuple[Point, ...]:
    points = []
    for t in _linspace(0.0, 1.0, samples):
        a = t * t * (3 - 2 * t)
        b, c = t * (1 - t) ** 2, t * t * (1 - t)
        points.append(
            Point(
                start.x + a * (end.x - start.x) + b * u.x - c * v.x,
                start.y + a * (end.y - start.y) + b * u.y - c * v.y,
            )
        )
    return tuple(points)


def build_track_geometry(
    track_id: int,
    control_points: tuple[TrackControlPoint, ...],
    samples_per_segment: int = 100,
    *,
    clamped: bool = False,
) -> TrackGeometry:
    if len(control_points) < 2:
        raise ValueError("control_points must contain at least 2 points")
    if samples_per_segment < 2:
        raise ValueError("samples_per_segment must be at least 2")

    extended = _extend_endpoints(control_points)
    tangents = _clamped_tangents(control_points) if clamped else None
    dense_points: list[Point] = []
    visibility_region_ids: list[int] = []
    visible_region = 0
    previous_segment_was_occluded = False
    for index in range(len(extended) - 3):
        if tangents is not None:
            segment = _hermite_segment(
                control_points[index],
                control_points[index + 1],
                tangents[index],
                tangents[index + 1],
                samples_per_segment,
            )
        else:
            segment = centripetal_catmull_rom(
                extended[index],
                extended[index + 1],
                extended[index + 2],
                extended[index + 3],
                samples=samples_per_segment,
            )
        dense_points.extend(segment)
        # The flag describes the segment arriving at this control point.
        # Using either endpoint erases the entire first segment past the exit.
        segment_is_occluded = control_points[index + 1].flag == OCCLUDED_CONTROL_POINT_FLAG
        if previous_segment_was_occluded and not segment_is_occluded:
            visible_region += 1
        visibility_region_ids.extend(
            [OCCLUDED_VISIBILITY_REGION if segment_is_occluded else visible_region] * len(segment)
        )
        previous_segment_was_occluded = segment_is_occluded

    points = tuple(dense_points)
    return TrackGeometry(
        track_id=track_id,
        points=points,
        cumulative_distances=_cumulative_distances(points),
        visibility_region_ids=tuple(visibility_region_ids),
    )


def build_level_geometry(
    topology: LevelTopology,
    samples_per_segment: int = 100,
) -> LevelGeometry:
    return LevelGeometry(
        level_id=topology.level_id,
        tracks=tuple(
            build_track_geometry(
                track_id,
                track,
                samples_per_segment=samples_per_segment,
                clamped=topology.level_id == "space",
            )
            for track_id, track in enumerate(topology.tracks)
        ),
    )


def _next_t(t_start: float, p_start: Point, p_end: Point) -> float:
    return t_start + math.sqrt(_distance(p_start, p_end))


def _distance(a: Point, b: Point) -> float:
    return math.hypot(b.x - a.x, b.y - a.y)


def _linspace(start: float, stop: float, count: int) -> tuple[float, ...]:
    if count == 1:
        return (start,)
    step = (stop - start) / (count - 1)
    return tuple(start + step * index for index in range(count))


def _catmull_rom_point(
    p0: Point,
    p1: Point,
    p2: Point,
    p3: Point,
    t0: float,
    t1: float,
    t2: float,
    t3: float,
    t: float,
) -> Point:
    a1 = _interpolate_point(p0, p1, t0, t1, t)
    a2 = _interpolate_point(p1, p2, t1, t2, t)
    a3 = _interpolate_point(p2, p3, t2, t3, t)
    b1 = _interpolate_point(a1, a2, t0, t2, t)
    b2 = _interpolate_point(a2, a3, t1, t3, t)
    return _interpolate_point(b1, b2, t1, t2, t)


def _interpolate_point(a: Point, b: Point, t_a: float, t_b: float, t: float) -> Point:
    denominator = t_b - t_a
    if abs(denominator) < 1e-9:
        return Point(a.x, a.y)
    left = (t_b - t) / denominator
    right = (t - t_a) / denominator
    return Point(left * a.x + right * b.x, left * a.y + right * b.y)


def _extend_endpoints(control_points: tuple[TrackControlPoint, ...]) -> tuple[Point, ...]:
    first = control_points[0]
    second = control_points[1]
    before_first = Point(2 * first.x - second.x, 2 * first.y - second.y)

    last = control_points[-1]
    before_last = control_points[-2]
    after_last = Point(2 * last.x - before_last.x, 2 * last.y - before_last.y)

    return (before_first, *control_points, after_last)


def _cumulative_distances(points: tuple[Point, ...]) -> tuple[float, ...]:
    if not points:
        return ()

    distances = [0.0]
    total = 0.0
    for previous, current in pairwise(points):
        total += _distance(previous, current)
        distances.append(total)
    return tuple(distances)
