"""Color classification helpers for launcher and ball perception."""

from __future__ import annotations

from functools import lru_cache

import cv2
import numpy as np

UNKNOWN_COLOR = "unknown"


def _hex_to_bgr(hex_color: str) -> tuple[int, int, int]:
    rgb = tuple(int(hex_color.lstrip("#")[index : index + 2], 16) for index in (0, 2, 4))
    return rgb[::-1]


COLOR_PROFILES_BGR: dict[str, tuple[tuple[int, int, int], ...]] = {
    "red": (_hex_to_bgr("#d8040d"), _hex_to_bgr("#ee131c")),
    "yellow": (_hex_to_bgr("#ffff28"), _hex_to_bgr("#bc9518")),
    "green": (_hex_to_bgr("#38ff4c"), _hex_to_bgr("#367946")),
    "blue": (_hex_to_bgr("#36e2ff"), _hex_to_bgr("#32208d")),
    "purple": (_hex_to_bgr("#fb8df7"), _hex_to_bgr("#9e16a4")),
    "white": (_hex_to_bgr("#cec0ad"),),
}

_LABELS = (UNKNOWN_COLOR, "red", "yellow", "green", "blue", "purple", "white")
_WHITE = _LABELS.index("white")
# The bright and shaded portions of a marble share a hue even when their
# saturations differ greatly. Hue wraps at 180 in OpenCV.
_HUE_LABEL = np.zeros(180, dtype=np.uint8)
_HUE_LABEL[168:] = _HUE_LABEL[:11] = 1
_HUE_LABEL[15:39] = 2
_HUE_LABEL[42:83] = 3
_HUE_LABEL[87:134] = 4
_HUE_LABEL[136:166] = 5


@lru_cache(maxsize=8)
def _circle_mask(radius: int) -> np.ndarray:
    y, x = np.ogrid[-radius : radius + 1, -radius : radius + 1]
    return x * x + y * y <= radius * radius


def classify_entity_color(
    frame_bgr: np.ndarray,
    cx: float,
    cy: float,
    radius: int = 11,
    *,
    min_value: float = 0.0,
    min_valid_fraction: float = 0.0,
    min_dominant_fraction: float = 0.0,
    reject_score_text: bool = False,
) -> str:
    """Classify the dominant Zuma ball color around a circular sample region.

    Count votes by hue with a separate brightness gate for low-saturation
    white marbles. A dark patch or an empty frog socket cannot vote white.
    """
    if not 0.0 <= min_value <= 255.0:
        raise ValueError("min_value must be between 0 and 255")
    if not 0.0 <= min_valid_fraction <= 1.0:
        raise ValueError("min_valid_fraction must be between 0 and 1")
    if not 0.0 <= min_dominant_fraction <= 1.0:
        raise ValueError("min_dominant_fraction must be between 0 and 1")
    height, width = frame_bgr.shape[:2]
    x, y = int(cx), int(cy)
    if radius <= 0 or not (0 <= x < width and 0 <= y < height):
        return UNKNOWN_COLOR
    left, top = x - radius, y - radius
    x1, y1 = max(0, left), max(0, top)
    x2, y2 = min(width, x + radius + 1), min(height, y + radius + 1)
    mask = _circle_mask(radius)[y1 - top : y2 - top, x1 - left : x2 - left]
    labels = _pixel_labels(frame_bgr[y1:y2, x1:x2], min_value)
    labels[~mask] = 0
    counts = np.bincount(labels.ravel(), minlength=len(_LABELS))
    counts[0] = 0
    valid = int(counts.sum())
    area = np.count_nonzero(mask)
    if valid < 5 or valid < min_valid_fraction * area:
        return UNKNOWN_COLOR
    winner = int(counts.argmax())
    if counts[winner] < min_dominant_fraction * valid:
        return UNKNOWN_COLOR
    # Floating +50/+100 labels follow the track. Their thin yellow strokes
    # can win the hue vote, but cover much less of the disk than a marble.
    if reject_score_text and _LABELS[winner] == "yellow" and counts[winner] < 0.45 * area:
        return UNKNOWN_COLOR
    return _LABELS[winner]


def _pixel_labels(pixels: np.ndarray, min_value: float) -> np.ndarray:
    h, s, v = cv2.split(cv2.cvtColor(pixels, cv2.COLOR_BGR2HSV))
    labels = _HUE_LABEL[h]
    # The empty tongue is mauve, with little saturation. Do not let it
    # compete as a purple ball while the launcher reloads.
    labels[s < 90] = 0
    labels[(s <= 78) & (v >= 135) & ((h < 40) | (h > 169) | (s < 20))] = _WHITE
    labels[v < max(76, min_value)] = 0
    return labels


def classify_track_colors(frame: np.ndarray, centers: list[tuple[int, int]]) -> list[str]:
    """Vote over all track disks in one HSV conversion and one histogram."""
    radius = 13
    size = radius * 2 + 1
    colors = [UNKNOWN_COLOR] * len(centers)
    patches = []
    indices = []
    height, width = frame.shape[:2]
    for i, (x, y) in enumerate(centers):
        if radius <= x < width - radius and radius <= y < height - radius:
            patches.append(frame[y - radius : y + radius + 1, x - radius : x + radius + 1])
            indices.append(i)
        else:
            colors[i] = classify_entity_color(
                frame,
                x,
                y,
                radius=radius,
                min_valid_fraction=0.25,
                min_dominant_fraction=0.5,
                reject_score_text=True,
            )
    if not indices:
        return colors
    disks = _pixel_labels(np.vstack(patches), 0.0).reshape(-1, size, size)[:, _circle_mask(radius)]
    count, area = disks.shape
    bins = len(_LABELS)
    labels = disks + np.arange(count, dtype=np.int32)[:, None] * bins
    hist = np.bincount(labels.ravel(), minlength=count * bins).reshape(count, bins)
    hist[:, 0] = 0
    valid = hist.sum(axis=1)
    winners = hist.argmax(axis=1)
    votes = hist[np.arange(count), winners]
    accept = (valid >= area * 0.25) & (votes >= valid * 0.5)
    accept &= (winners != _LABELS.index("yellow")) | (votes >= area * 0.45)
    for i in np.flatnonzero(accept).tolist():
        colors[indices[i]] = _LABELS[winners[i]]
    return colors
