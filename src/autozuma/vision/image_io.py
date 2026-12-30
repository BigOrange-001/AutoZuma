"""Image I/O helpers that work with Unicode paths on Windows."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from autozuma.core.models import AssetLoadError, ImageAsset


def read_bgr_image(path: Path) -> np.ndarray:
    try:
        buffer = np.fromfile(path, dtype=np.uint8)
    except OSError as exc:
        raise AssetLoadError(f"Cannot read image file: {path}") from exc

    image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        raise AssetLoadError(f"Image file is empty or unsupported: {path}")
    return image


def write_bgr_image(path: Path, image_bgr: np.ndarray, params: tuple[int, ...] = ()) -> None:
    """Surface failed evidence writes even when OpenCV cannot open the filename."""
    ok, buffer = cv2.imencode(path.suffix, image_bgr, params)
    if not ok:
        raise ValueError(f"Could not encode image: {path}")
    buffer.tofile(path)


def to_gray(image_bgr: np.ndarray) -> np.ndarray:
    if image_bgr.ndim != 3 or image_bgr.shape[2] != 3:
        raise AssetLoadError("Expected a BGR image with 3 channels.")
    return cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)


def native_background_confidence(
    frame_bgr: np.ndarray, background_bgr: np.ndarray, correlation: float
) -> float:
    """Verify exposed native scenery when marbles dominate image variance.

    Dense late boards can drive full-image correlation almost to zero.
    Require the same local colors in distributed regions away from the HUD.
    """
    if (
        correlation >= 0.50
        or frame_bgr.shape != (480, 640, 3)
        or frame_bgr.shape != background_bgr.shape
    ):
        return correlation
    observed = frame_bgr[48::8, ::8]
    template = background_bgr[48::8, ::8]
    evidence = cv2.inRange(cv2.absdiff(observed, template), (0, 0, 0), (10, 10, 10))
    fraction = cv2.countNonZero(evidence) / evidence.size
    if fraction < 0.30:
        return correlation
    regions = evidence.reshape(2, 27, 2, 40)
    if np.count_nonzero(np.count_nonzero(regions, axis=(1, 3)) > 0.15 * 27 * 40) < 3:
        return correlation
    return max(correlation, fraction)


def match_background(frame: np.ndarray, background: np.ndarray) -> tuple[float, tuple[int, int]]:
    """Match grayscale backgrounds, avoiding a sliding FFT for the native client size."""
    if frame.shape != background.shape:
        match = cv2.matchTemplate(frame, background, cv2.TM_CCOEFF_NORMED)
        _, confidence, _, location = cv2.minMaxLoc(match)
        return confidence, location

    # For a single location the centered dot product follows directly from
    # the squared difference and the two images' means and variances.
    mean_a, std_a = cv2.meanStdDev(frame)
    mean_b, std_b = cv2.meanStdDev(background)
    a, b = float(std_a[0, 0]), float(std_b[0, 0])
    if b == 0.0:
        return 1.0, (0, 0)  # Match OpenCV's constant-template behavior.
    if a == 0.0:
        return 0.0, (0, 0)
    mean_delta = float(mean_a[0, 0] - mean_b[0, 0])
    mse = cv2.norm(frame, background, cv2.NORM_L2SQR) / frame.size
    confidence = (a * a + b * b + mean_delta * mean_delta - mse) / (2.0 * a * b)
    return max(-1.0, min(1.0, confidence)), (0, 0)


def load_image_asset(path: Path) -> ImageAsset:
    bgr = read_bgr_image(path)
    return ImageAsset(path=path, bgr=bgr, gray=to_gray(bgr))
