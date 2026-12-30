"""Distinguish fragments of a burst marble from the shaded, intact sprite."""

import cv2
import numpy as np

from autozuma.core.models import BallEntity

_NEIGHBORS = np.ones((3, 3), np.uint8)
_NEIGHBORS[1, 1] = 0


def _patch(frame: np.ndarray, x: float, y: float) -> np.ndarray | None:
    x0, y0 = round(x), round(y)
    if x0 < 11 or y0 < 11 or x0 + 11 >= frame.shape[1] or y0 + 11 >= frame.shape[0]:
        return None
    return frame[y0 - 11 : y0 + 12, x0 - 11 : x0 + 12]


def _peaks(crop: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    return cv2.subtract(gray, cv2.dilate(gray, _NEIGHBORS))


def has_burst_texture(frame: np.ndarray, x: float, y: float, color: str | None = None) -> bool:
    """Look for isolated bright flecks inside a 21 px square, at native size."""
    crop = _patch(frame, x, y)
    if crop is None:
        return False
    peaks = _peaks(crop)[1:-1, 1:-1]
    # A single glint also occurs on real marbles and power-ups.
    return bool(
        np.count_nonzero(peaks > 25) >= 3
        and np.count_nonzero(peaks > 12) >= 6
        and (color != "white" or peaks.max() > 50)
    )


def remove_burst_textures(frame: np.ndarray, entities: list[BallEntity]) -> tuple[BallEntity, ...]:
    """Check a whole dynamic board with one grayscale conversion and dilation."""
    patches = []
    indices = []
    for i, entity in enumerate(entities):
        crop = _patch(frame, entity.x, entity.y)
        if crop is not None:
            patches.append(crop)
            indices.append(i)
    if not patches:
        return tuple(entities)
    # Each tile includes its own one-pixel halo. Adjacent tiles cannot
    # contribute to the retained responses of the 3x3 filter.
    peaks = _peaks(np.vstack(patches)).reshape(-1, 23, 23)[:, 1:-1, 1:-1]
    speckled = (np.count_nonzero(peaks > 25, axis=(1, 2)) >= 3) & (
        np.count_nonzero(peaks > 12, axis=(1, 2)) >= 6
    )
    # The rotating white sprite has several small, fixed glints. True
    # fragments also have stronger local peaks against the dark backdrop.
    rejected = {
        indices[j]
        for j in np.flatnonzero(speckled)
        if entities[indices[j]].color != "white" or peaks[j].max() > 50
    }
    return tuple(e for i, e in enumerate(entities) if i not in rejected)
