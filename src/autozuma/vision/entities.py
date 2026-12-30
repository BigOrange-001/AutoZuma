"""Stateless ball-chain detection from an aligned game ROI."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from functools import lru_cache

import cv2
import numpy as np

from autozuma.core.models import BallEntity, LevelRuntimeAssets, TrackGeometry
from autozuma.vision.bursts import remove_burst_textures
from autozuma.vision.colors import classify_track_colors
from autozuma.vision.image_io import to_gray
from autozuma.vision.powerups import detect_powerups

BALL_RADIUS = 15.0
TRACK_GATING_EPSILON = 12.0
FOREGROUND_THRESHOLD = 30
CHANNEL_THRESHOLD = 60
DISTANCE_PEAK_THRESHOLD = 9.5
ENTITY_DEDUP_DISTANCE = 24.0
PROJECTION_CONFLICT_DISTANCE = 12.0
PROJECTION_SUPPORT_GAP_PX = 48.0
SPACE_FOREGROUND_VALUE_THRESHOLD = 145
SPACE_BALL_RADIUS = 18.0
SPACE_TRACK_GATING_EPSILON = 11.0
SPACE_DISTANCE_PEAK_THRESHOLD = 8.0
SPACE_CLOSE_KERNEL_SIZE = 9
_CELL_SIZE = 20


@dataclass(frozen=True, eq=False)
class _TrackKey:
    """Cache immutable geometry by identity without hashing thousands of samples per frame."""

    track: TrackGeometry

    def __hash__(self) -> int:
        return id(self.track)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _TrackKey) and self.track is other.track


@dataclass(frozen=True)
class _TrackProjection:
    mask: np.ndarray
    indices: np.ndarray
    visible_points: np.ndarray
    nearby: np.ndarray

    def nearest(self, peaks: np.ndarray, radius: float) -> tuple[np.ndarray, np.ndarray]:
        """Return in-radius peak offsets and matching track indices in path order."""
        if radius > _CELL_SIZE or not self.nearby.size:
            distances, offsets = cv2.batchDistance(
                peaks, self.visible_points, cv2.CV_32F, normType=cv2.NORM_L2SQR, K=1
            )
            kept = np.flatnonzero(distances[:, 0] <= radius**2)
            return kept, self.indices[offsets[kept, 0]]
        x, y = (peaks.astype(np.int32) // _CELL_SIZE).T
        candidates = self.nearby[y, x]
        # All padding entries are masked below. Clipped gather avoids
        # interpreting -1 as an index into the far end of the track.
        delta = np.take(self.visible_points, candidates, axis=0, mode="clip") - peaks[:, None, :]
        distances = np.einsum("ijk,ijk->ij", delta, delta)
        distances[candidates < 0] = np.inf
        best = distances.argmin(axis=1)
        kept = np.flatnonzero(distances[np.arange(len(best)), best] <= radius**2)
        return kept, self.indices[candidates[kept, best[kept]]]


def _neighbor_table(points: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """Preindex all visible samples in each cell and its eight neighbors.

    A peak within the gate cannot be further than one cell away on either
    axis. Stable order resolves exact ties the same way as a full scan.
    """
    rows, cols = ((d + _CELL_SIZE - 1) // _CELL_SIZE for d in shape)
    cells = np.floor(points / _CELL_SIZE).astype(np.int32)
    neighbors = np.array([(x, y) for x in (-1, 0, 1) for y in (-1, 0, 1)], np.int32)
    x, y = (cells[:, None, :] + neighbors).reshape(-1, 2).T
    valid = (x >= 0) & (x < cols) & (y >= 0) & (y < rows)
    indices = np.flatnonzero(valid) // 9
    codes = y[valid] * cols + x[valid]
    counts = np.bincount(codes, minlength=rows * cols)
    width = int(counts.max(initial=0))
    if width > 512 or width * rows * cols > 1_000_000:
        return np.empty(0, np.int32)
    table = np.full((rows * cols, width), -1, np.int32)
    order = np.argsort(codes, kind="stable")
    start = np.cumsum(counts) - counts
    table[codes[order], np.arange(order.size) - start[codes[order]]] = indices[order]
    return table.reshape(rows, cols, width)


@lru_cache(maxsize=16)
def _prepare_projection(
    key: _TrackKey, shape: tuple[int, int], ball_radius: float
) -> _TrackProjection:
    points = _track_points_array(key.track)
    indices = _visible_track_indices(key.track)
    visible = points[indices].astype(np.float32)
    return _TrackProjection(
        mask=_build_track_mask(shape, points, ball_radius),
        indices=indices,
        visible_points=visible,
        nearby=_neighbor_table(visible, shape),
    )


def detect_level_entities(
    frame_roi_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    p_start_exclude: float = 0.0,
    p_end_exclude: float = 0.0,
) -> tuple[BallEntity, ...]:
    """Detect the track balls and read their power-up icons."""
    selected = list(locate_level_entities(frame_roi_bgr, level, p_start_exclude, p_end_exclude))
    for index, kind in detect_powerups(frame_roi_bgr, selected).items():
        selected[index] = replace(selected[index], powerup=kind)
    return tuple(selected)


def locate_level_entities(
    frame_roi_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    p_start_exclude: float = 0.0,
    p_end_exclude: float = 0.0,
) -> tuple[BallEntity, ...]:
    """Track geometry and colors on every frame, even during reload."""
    if level.background is None:
        if not level.requires_special_detection or level.level_id != "space":
            return ()
        entities: list[BallEntity] = []
        for track in level.geometry.tracks:
            entities.extend(
                detect_space_track_entities(
                    frame_roi_bgr=frame_roi_bgr,
                    track=track,
                    p_start_exclude=p_start_exclude,
                    p_end_exclude=p_end_exclude,
                )
            )
        return tuple(_resolve_projection_conflicts(entities, level.geometry.tracks))

    entities: list[BallEntity] = []
    foreground = _build_foreground_mask(
        frame_roi_bgr, level.background.bgr, getattr(level.background, "gray", None)
    )
    for track in level.geometry.tracks:
        entities.extend(
            detect_track_entities(
                frame_roi_bgr=frame_roi_bgr,
                background_bgr=level.background.bgr,
                track=track,
                p_start_exclude=p_start_exclude,
                p_end_exclude=p_end_exclude,
                foreground_mask=foreground,
            )
        )
    resolved = _resolve_projection_conflicts(entities, level.geometry.tracks)
    if foreground.shape == (480, 640):
        # A track often enters through the HUD or the stone frame. Peaks
        # there vote for the rail color (usually white). Clip centers only
        # after projection and deduplication: cropping the mask itself can
        # displace the first playable ball by half a diameter.
        return tuple(e for e in resolved if 8 <= e.x < 632 and 24 <= e.y < 472)
    return tuple(resolved)


def detect_space_track_entities(
    frame_roi_bgr: np.ndarray,
    track: TrackGeometry,
    p_start_exclude: float = 0.0,
    p_end_exclude: float = 0.0,
) -> tuple[BallEntity, ...]:
    """Detect bright ball bodies along a known track over the animated space backdrop."""
    if not track.points:
        return ()

    projection = _prepare_projection(_TrackKey(track), frame_roi_bgr.shape[:2], SPACE_BALL_RADIUS)
    foreground_mask = _build_space_foreground_mask(frame_roi_bgr)
    native = foreground_mask.shape == (480, 640)
    if native:
        # The stone rails otherwise fuse to the incoming chain and can
        # yield an entire false white run at x=0. Leave the playing area.
        foreground_mask[:31] = foreground_mask[467:] = 0
        foreground_mask[:, :12] = foreground_mask[:, 628:] = 0
    roi_mask = cv2.bitwise_and(foreground_mask, projection.mask)
    peak_xs, peak_ys = _track_peaks(
        roi_mask,
        SPACE_CLOSE_KERNEL_SIZE,
        _space_peak_thresholds() if native else SPACE_DISTANCE_PEAK_THRESHOLD,
    )
    entities = _project_peaks_to_track(
        frame_roi_bgr=frame_roi_bgr,
        peak_xs=peak_xs,
        peak_ys=peak_ys,
        track=track,
        projection=projection,
        p_start_exclude=p_start_exclude,
        p_end_exclude=p_end_exclude,
        track_gating_epsilon=SPACE_TRACK_GATING_EPSILON,
    )
    # Bright debris survives thresholding on this animated background,
    # including secondary cascades well away from our first impact.
    return remove_burst_textures(frame_roi_bgr, entities) if native else tuple(entities)


def detect_track_entities(
    frame_roi_bgr: np.ndarray,
    background_bgr: np.ndarray,
    track: TrackGeometry,
    p_start_exclude: float = 0.0,
    p_end_exclude: float = 0.0,
    ball_radius: float = BALL_RADIUS,
    track_gating_epsilon: float = TRACK_GATING_EPSILON,
    *,
    foreground_mask: np.ndarray | None = None,
) -> tuple[BallEntity, ...]:
    """Detect ball entities near a single dense track geometry."""
    if not track.points:
        return ()

    projection = _prepare_projection(_TrackKey(track), frame_roi_bgr.shape[:2], ball_radius)
    if foreground_mask is None:
        foreground_mask = _build_foreground_mask(frame_roi_bgr, background_bgr)
    roi_mask = cv2.bitwise_and(foreground_mask, projection.mask)

    peak_xs, peak_ys = _track_peaks(roi_mask, 7, DISTANCE_PEAK_THRESHOLD)
    entities = _project_peaks_to_track(
        frame_roi_bgr=frame_roi_bgr,
        peak_xs=peak_xs,
        peak_ys=peak_ys,
        track=track,
        projection=projection,
        p_start_exclude=p_start_exclude,
        p_end_exclude=p_end_exclude,
        track_gating_epsilon=track_gating_epsilon,
    )
    return tuple(entities)


def _track_points_array(track: TrackGeometry) -> np.ndarray:
    return np.array([(point.x, point.y) for point in track.points], dtype=np.float64)


def _build_track_mask(
    shape: tuple[int, int],
    track_points: np.ndarray,
    ball_radius: float,
) -> np.ndarray:
    mask = np.zeros(shape, dtype=np.uint8)
    polyline_points = np.int32(track_points).reshape((-1, 1, 2))
    cv2.polylines(
        mask,
        [polyline_points],
        isClosed=False,
        color=255,
        thickness=int(ball_radius * 2 - 4),
    )
    return mask


def _build_foreground_mask(
    frame: np.ndarray, background: np.ndarray, background_gray: np.ndarray | None = None
) -> np.ndarray:
    # A marble and the stone behind it can be nearly isoluminant. Keep
    # saturated channel changes even when little changes in grayscale.
    if background_gray is None:
        background_gray = to_gray(background)
    diff = cv2.absdiff(to_gray(frame), background_gray)
    _, foreground_mask = cv2.threshold(diff, FOREGROUND_THRESHOLD, 255, cv2.THRESH_BINARY)
    unchanged = cv2.inRange(cv2.absdiff(frame, background), (0, 0, 0), (CHANNEL_THRESHOLD,) * 3)
    return cv2.bitwise_or(foreground_mask, cv2.bitwise_not(unchanged))


def _build_space_foreground_mask(frame_roi_bgr: np.ndarray) -> np.ndarray:
    # V = max(B,G,R). Avoid allocating an HSV frame for a single channel.
    return cv2.bitwise_not(
        cv2.inRange(frame_roi_bgr, (0, 0, 0), (SPACE_FOREGROUND_VALUE_THRESHOLD - 1,) * 3)
    )


@lru_cache(maxsize=1)
def _space_peak_thresholds() -> np.ndarray:
    # On the top arc the score panel covers almost half a marble. Restrict
    # the lower radius threshold to the affected band.
    thresholds = np.full((480, 640), SPACE_DISTANCE_PEAK_THRESHOLD, np.float32)
    thresholds[:42, 120:530] = 4.0
    thresholds.flags.writeable = False
    return thresholds


def _track_peaks(
    mask: np.ndarray, close_size: int, threshold: float | np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Keep the original mask boundary, or enough zeros around all foreground."""
    x, y, width, height = cv2.boundingRect(mask)
    if not width:
        return np.empty(0, dtype=np.int32), np.empty(0, dtype=np.int32)
    # Two close radii plus two open radii and one background pixel for
    # the distance transform. The resulting outside distance is exactly 0.
    margin = close_size + 2
    left, top = max(0, x - margin), max(0, y - margin)
    crop = mask[top : y + height + margin, left : x + width + margin]
    if isinstance(threshold, np.ndarray):
        threshold = threshold[top : top + crop.shape[0], left : left + crop.shape[1]]
    closed = cv2.morphologyEx(
        crop,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_size, close_size)),
    )
    opened = cv2.morphologyEx(
        closed,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)),
    )
    xs, ys = _find_distance_transform_peaks(opened, threshold)
    return xs + left, ys + top


def _find_distance_transform_peaks(
    mask: np.ndarray,
    threshold: float | np.ndarray = DISTANCE_PEAK_THRESHOLD,
) -> tuple[np.ndarray, np.ndarray]:
    distance_transform = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    local_max = cv2.dilate(distance_transform, np.ones((13, 13), np.uint8))
    peaks = cv2.bitwise_and(
        cv2.compare(distance_transform, local_max, cv2.CMP_EQ),
        cv2.compare(distance_transform, threshold, cv2.CMP_GT),
    )
    points = cv2.findNonZero(peaks)
    if points is None:
        return np.empty(0, dtype=np.int32), np.empty(0, dtype=np.int32)
    coordinates = points.reshape(-1, 2)
    return coordinates[:, 0], coordinates[:, 1]


def _project_peaks_to_track(
    frame_roi_bgr: np.ndarray,
    peak_xs: np.ndarray,
    peak_ys: np.ndarray,
    track: TrackGeometry,
    projection: _TrackProjection,
    p_start_exclude: float,
    p_end_exclude: float,
    track_gating_epsilon: float,
) -> list[BallEntity]:
    entities: list[BallEntity] = []
    total_track_length = track.cumulative_distances[-1]
    if projection.indices.size == 0 or not peak_xs.size:
        return entities
    peaks = np.column_stack((peak_xs, peak_ys)).astype(np.float32)
    kept, indices = projection.nearest(peaks, track_gating_epsilon)
    centers: list[tuple[int, int]] = []
    path_indices = []
    for offset in np.argsort(indices, kind="stable"):
        track_index = int(indices[offset])

        distance_along_path = track.cumulative_distances[track_index]
        if distance_along_path < p_start_exclude:
            continue
        if total_track_length - distance_along_path < p_end_exclude:
            continue

        x, y = int(peak_xs[kept[offset]]), int(peak_ys[kept[offset]])
        if centers and math.dist((x, y), centers[-1]) <= ENTITY_DEDUP_DISTANCE:
            continue
        centers.append((x, y))
        path_indices.append(track_index)
    colors = classify_track_colors(frame_roi_bgr, centers)
    for (x, y), track_index, color in zip(centers, path_indices, colors, strict=True):
        entities.append(
            BallEntity(
                x=x,
                y=y,
                track_id=track.track_id,
                track_idx=track_index,
                color=color,
                visibility_region=_visibility_region(track, track_index),
            )
        )

    return entities


def _visible_track_indices(track: TrackGeometry) -> np.ndarray:
    if len(track.visibility_region_ids) != len(track.points):
        return np.arange(len(track.points), dtype=np.int64)
    return np.flatnonzero(np.asarray(track.visibility_region_ids) >= 0)


def _visibility_region(track: TrackGeometry, track_idx: int) -> int:
    if len(track.visibility_region_ids) != len(track.points):
        return 0
    return track.visibility_region_ids[track_idx]


def _resolve_projection_conflicts(
    entities: list[BallEntity],
    tracks: tuple[TrackGeometry, ...],
) -> list[BallEntity]:
    """Keep one topological assignment for each spatially indistinguishable ball."""
    if len(tracks) < 2 or len(entities) < 2:
        return entities

    groups: list[list[BallEntity]] = []
    for entity in entities:
        group = next(
            (
                candidate_group
                for candidate_group in groups
                if any(
                    math.hypot(entity.x - other.x, entity.y - other.y)
                    <= PROJECTION_CONFLICT_DISTANCE
                    for other in candidate_group
                )
            ),
            None,
        )
        if group is None:
            groups.append([entity])
        else:
            group.append(entity)

    track_by_id = {track.track_id: track for track in tracks}
    selected: list[BallEntity] = []
    for group in groups:
        track_ids = {entity.track_id for entity in group}
        if len(group) == 1 or len(track_ids) == 1:
            selected.extend(group)
            continue
        conflict_ids = {id(entity) for entity in group}
        selected.append(
            max(
                group,
                key=lambda entity: _projection_support_key(
                    entity,
                    entities,
                    conflict_ids,
                    track_by_id,
                ),
            )
        )

    selected.sort(key=lambda entity: (entity.track_id, entity.track_idx))
    return selected


def _projection_support_key(
    entity: BallEntity,
    entities: list[BallEntity],
    conflict_ids: set[int],
    track_by_id: dict[int, TrackGeometry],
) -> tuple[int, int, int, float, int, int]:
    arc = track_by_id[entity.track_id].cumulative_distances
    neighbors = [
        other
        for other in entities
        if id(other) not in conflict_ids
        and other.track_id == entity.track_id
        and other.visibility_region == entity.visibility_region
        and 0 < abs(arc[other.track_idx] - arc[entity.track_idx]) < PROJECTION_SUPPORT_GAP_PX
    ]
    has_previous = any(other.track_idx < entity.track_idx for other in neighbors)
    has_next = any(other.track_idx > entity.track_idx for other in neighbors)
    matching_color_count = sum(other.color == entity.color for other in neighbors)
    projection_error = _projection_error(entity, track_by_id.get(entity.track_id))
    return (
        int(has_previous) + int(has_next),
        len(neighbors),
        matching_color_count,
        -projection_error,
        -entity.track_id,
        -entity.track_idx,
    )


def _projection_error(entity: BallEntity, track: TrackGeometry | None) -> float:
    if track is None or not 0 <= entity.track_idx < len(track.points):
        return float("inf")
    point = track.points[entity.track_idx]
    return math.hypot(entity.x - point.x, entity.y - point.y)
