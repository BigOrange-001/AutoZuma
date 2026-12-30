"""Conservative visual detection of special marbles during their icon pulse."""

from __future__ import annotations

import cv2
import numpy as np

from autozuma.core.models import BallEntity
from autozuma.vision.colors import UNKNOWN_COLOR

_RADIUS = 18
_NAMES = ("bomb", "accuracy", "slow", "reverse")
_MIN_SCORE = np.array([0.59, 0.57, 0.52, 0.54], dtype=np.float32)


def _icon_filters() -> tuple[np.ndarray, ...]:
    """Generate contrast filters for a hole, target, two bars and arrow."""
    y, x = np.ogrid[-12:13, -12:13]
    radius = np.hypot(x, y)
    bomb = np.where(radius <= 7, -1, np.where(radius <= 11, 1, 0))
    accuracy = np.where((radius <= 3) | (np.abs(radius - 9) < 2), -1, 1)
    box = (np.abs(x) < 11) & (np.abs(y) < 12)
    bar = (np.abs(y) < 8) & (2 < np.abs(x)) & (np.abs(x) < 7)
    slow = np.where(box & ~bar, -1, 1)
    tip = (np.abs(x * 0.63 + np.abs(y) - 8.5) < 1.7) & (x >= -7)
    shaft = (np.abs(y) <= 2) & (x <= 3)
    reverse = np.where(shaft | tip, -1, 1)
    return tuple(
        cv2.GaussianBlur(np.float32(icon * (radius < 12.5)), (5, 5), 1.1)[::2, ::2].copy()
        for icon in (bomb, accuracy, slow, reverse)
    )


_FILTERS = _icon_filters()


def detect_powerups(frame: np.ndarray, entities: list[BallEntity]) -> dict[int, str]:
    """Return entity indices with a strong, unambiguous icon match.

    Search within five pixels of each observed center. A pulse may be
    invisible at peak brightness, so missing evidence carries no bonus.
    """
    height, width = frame.shape[:2]
    patches = []
    indices = []
    r = _RADIUS
    for i, entity in enumerate(entities):
        x, y = int(entity.x), int(entity.y)
        if entity.color == UNKNOWN_COLOR or not (r <= x <= width - r and r <= y <= height - r):
            continue
        patches.append(frame[y - r : y + r, x - r : x + r])
        indices.append(i)
    if not patches:
        return {}

    # Pack tiles vertically so each icon requires just one native call.
    # Ignore all responses which would straddle two tile boundaries.
    gray = cv2.cvtColor(np.vstack(patches), cv2.COLOR_BGR2GRAY)
    strip = cv2.resize(gray, (r, r * len(patches)), interpolation=cv2.INTER_AREA)
    strip = strip.astype(np.float32)
    valid_rows = r - _FILTERS[0].shape[0] + 1
    rows = np.arange(len(patches))[:, None] * r + np.arange(valid_rows)
    scores = np.column_stack(
        [
            cv2.matchTemplate(strip, icon, cv2.TM_CCOEFF_NORMED)[rows].max(axis=(1, 2))
            for icon in _FILTERS
        ]
    )
    matches = {}
    for row in np.flatnonzero(np.any(scores >= _MIN_SCORE, axis=1)):
        best = int(scores[row].argmax())
        if scores[row, best] < _MIN_SCORE[best]:
            continue
        if scores[row, best] - np.partition(scores[row], -2)[-2] >= 0.08:
            matches[indices[row]] = _NAMES[best]
    return matches
