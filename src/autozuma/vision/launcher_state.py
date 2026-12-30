"""Launcher state detection from an aligned game ROI."""

from __future__ import annotations

import math

import cv2
import numpy as np

from autozuma.core.models import LauncherState, LauncherTemplateSet, Point
from autozuma.vision.colors import UNKNOWN_COLOR, classify_entity_color
from autozuma.vision.image_io import to_gray

CURRENT_BALL_DISTANCE = 28
NEXT_BALL_DISTANCE = 25
MIN_LAUNCHER_CONFIDENCE = 0.80
NEXT_BALL_MIN_VALUE = 85.0
NEXT_BALL_MIN_VALID_FRACTION = 0.45
NEXT_BALL_MIN_DOMINANT_FRACTION = 0.60
_RAY_DEPTHS = np.arange(52, 148, 4)[:, None]
_RAY_OFFSETS = np.array([-3, 0, 3])


def accuracy_beam_visible(frame: np.ndarray, pivot: Point, angle_radians: float) -> bool:
    """Sample the cyan aiming beam outside the frog, along its observed angle."""
    if frame.shape[:2] != (480, 640):
        return False
    u, v = math.sin(angle_radians), math.cos(angle_radians)
    x = np.rint(pivot.x + _RAY_DEPTHS * u - _RAY_OFFSETS * v).astype(np.int32)
    y = np.rint(pivot.y + _RAY_DEPTHS * v + _RAY_OFFSETS * u).astype(np.int32)
    visible = (y > 30) & (y < 468) & (x > 10) & (x < 629)
    count = np.count_nonzero(visible)
    if count < 20:
        return False
    b, g, r = frame[y[visible], x[visible]].astype(np.int16).T
    cyan = (g - r > 68) & (b - r > 68) & (b > 100) & (g > 100) & (np.abs(b - g) < 65)
    return bool(np.count_nonzero(cyan) >= 0.24 * count)


def detect_launcher_state(
    frame_roi_bgr: np.ndarray,
    frog_pivot: Point,
    template_set: LauncherTemplateSet,
) -> LauncherState:
    """Detect launcher angle and visible ball colors from a game ROI."""
    live_roi = _extract_launcher_search_roi(frame_roi_bgr, frog_pivot, template_set.search_radius)
    if live_roi is None or not template_set.templates:
        return _unknown_launcher_state()

    live_gray = to_gray(live_roi)
    best_angle, min_error = _find_best_launcher_angle(live_gray, template_set)
    if best_angle is None or min_error is None:
        return _unknown_launcher_state()

    confidence = max(0.0, 1.0 - min_error / 255.0)
    if confidence < MIN_LAUNCHER_CONFIDENCE:
        # The camera zooms through a much larger frog between maps.
        # Color samples there are often the frog's bright eyes.
        return LauncherState(
            current_ball=UNKNOWN_COLOR,
            next_ball=UNKNOWN_COLOR,
            next_position=None,
            angle_degrees=None,
            confidence=confidence,
        )

    angle_radians = math.radians(best_angle)
    current_x = int(frog_pivot.x + CURRENT_BALL_DISTANCE * math.sin(angle_radians))
    current_y = int(frog_pivot.y + CURRENT_BALL_DISTANCE * math.cos(angle_radians))
    next_x = int(frog_pivot.x - NEXT_BALL_DISTANCE * math.sin(angle_radians))
    next_y = int(frog_pivot.y - NEXT_BALL_DISTANCE * math.cos(angle_radians))

    current = classify_entity_color(
        frame_roi_bgr,
        current_x,
        current_y,
        radius=8,
        min_valid_fraction=0.50,
        min_dominant_fraction=0.60,
    )
    if current != UNKNOWN_COLOR:
        # A projectile leaving the mouth can still cover the center sample.
        # Require the same ball six pixels closer to the frog as well.
        inner = classify_entity_color(
            frame_roi_bgr,
            round(frog_pivot.x + (CURRENT_BALL_DISTANCE - 6) * math.sin(angle_radians)),
            round(frog_pivot.y + (CURRENT_BALL_DISTANCE - 6) * math.cos(angle_radians)),
            radius=4,
            min_valid_fraction=0.35,
        )
        if current == "purple" and inner != current:
            # The rotating purple texture has a near-white specular highlight.
            # Confirm on either side of it before discarding a loaded round.
            inner = classify_entity_color(
                frame_roi_bgr,
                round(frog_pivot.x + 24 * math.sin(angle_radians)),
                round(frog_pivot.y + 24 * math.cos(angle_radians)),
                radius=6,
                min_valid_fraction=0.30,
            )
        if current != inner:
            current = UNKNOWN_COLOR
    return LauncherState(
        current_ball=current,
        next_ball=classify_entity_color(
            frame_roi_bgr,
            next_x,
            next_y,
            radius=5,
            min_value=NEXT_BALL_MIN_VALUE,
            min_valid_fraction=NEXT_BALL_MIN_VALID_FRACTION,
            min_dominant_fraction=NEXT_BALL_MIN_DOMINANT_FRACTION,
        ),
        next_position=Point(x=float(next_x), y=float(next_y)),
        angle_degrees=float(best_angle),
        confidence=confidence,
        accuracy_beam=current != UNKNOWN_COLOR
        and accuracy_beam_visible(frame_roi_bgr, frog_pivot, angle_radians),
    )


def _extract_launcher_search_roi(
    frame_roi_bgr: np.ndarray,
    frog_pivot: Point,
    search_radius: int,
) -> np.ndarray | None:
    expected_size = search_radius * 2
    height, width = frame_roi_bgr.shape[:2]
    y1 = max(0, int(frog_pivot.y) - search_radius)
    y2 = min(height, int(frog_pivot.y) + search_radius)
    x1 = max(0, int(frog_pivot.x) - search_radius)
    x2 = min(width, int(frog_pivot.x) + search_radius)
    live_roi = frame_roi_bgr[y1:y2, x1:x2].copy()
    if live_roi.size == 0 or live_roi.shape[:2] != (expected_size, expected_size):
        return None
    return live_roi


def _find_best_launcher_angle(
    live_gray: np.ndarray,
    template_set: LauncherTemplateSet,
) -> tuple[int | None, float | None]:
    min_error = float("inf")
    best_angle: int | None = None
    for angle, template in template_set.templates.items():
        if template.gray.shape != live_gray.shape:
            continue
        valid_count = cv2.countNonZero(template.match_mask)
        if valid_count == 0:
            continue

        error = cv2.norm(live_gray, template.gray, cv2.NORM_L1, template.match_mask) / valid_count
        if error < min_error:
            min_error = error
            best_angle = angle

    if best_angle is None:
        return None, None
    return best_angle, min_error


def _unknown_launcher_state() -> LauncherState:
    return LauncherState(
        current_ball=UNKNOWN_COLOR,
        next_ball=UNKNOWN_COLOR,
        next_position=None,
        angle_degrees=None,
        confidence=None,
    )
