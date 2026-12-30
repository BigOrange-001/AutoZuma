"""Read the native Winning Totals panel independently of the stage OCR."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from autozuma.core.models import AssetLoadError
from autozuma.vision.image_io import read_bgr_image

# Number of orange pixels per column in each 12-pixel glyph. The '1' can
# gain an extra edge pixel on the brighter side of the stone panel.
_GLYPHS = {
    "58A654466A85": "0",
    "9B4": "1",
    "AB4": "1",
    "34579B851": "2",
    "34568CA6": "3",
    "135655BBB2": "4",
    "2889985": "5",
    "58A876774": "6",
    "136888531": "7",
    "39B537C94": "8",
    "478467A84": "9",
    "664": ":",
}


@dataclass(frozen=True)
class WinningTotals:
    seconds: int
    gaps: int
    combos: int
    max_chain: int
    coins: int
    max_combo: int


def _line(frame: np.ndarray, x: int, y: int) -> str:
    ink = cv2.inRange(frame[y : y + 12, x : x + 78], (0, 81, 151), (54, 215, 255))
    profile = "".join(f"{count:X}" for count in np.count_nonzero(ink, axis=0))
    return "".join(_GLYPHS.get(s, "?") for s in profile.split("0") if s)


def read_winning_totals(frame: np.ndarray) -> WinningTotals | None:
    """Require all six fields, including a well-formed clock."""
    if frame.shape != (480, 640, 3):
        return None
    clock, *counts = [_line(frame, x, y) for y in (232, 251, 270) for x in (255, 475)]
    if not re.fullmatch(r"(?:\d+:)?\d{1,3}:[0-5]\d", clock):
        return None
    parts = list(map(int, clock.split(":")))
    if len(parts) == 3 and parts[1] >= 60:
        return None
    if not all(value.isdigit() for value in counts):
        return None
    seconds = sum(value * 60**i for i, value in enumerate(reversed(parts)))
    return WinningTotals(seconds, *map(int, counts))


def verify_clock(root: Path, stages: list[dict]) -> int | None:
    """Require two matching captures and agreement with the entire score sheet."""
    expected = {}
    for field in ("gaps", "combos", "coins", "max_chain", "max_combo"):
        values = [stage.get(field) for stage in stages]
        if not values or None in values:
            return None
        expected[field] = max(values) if field.startswith("max_") else sum(values)
    truncated = sum(stage["your_time_seconds"] for stage in stages)
    previous = None
    for path in sorted(root.glob("ending*.png"), reverse=True):
        try:
            frame = read_bgr_image(path)
        except (AssetLoadError, cv2.error):
            continue  # A live report may race a partially written frame.
        totals = read_winning_totals(frame)
        if totals is None:
            continue
        if not truncated <= totals.seconds < truncated + len(stages):
            continue
        if any(getattr(totals, key) != value for key, value in expected.items()):
            continue
        if previous == totals:
            return totals.seconds
        previous = totals
    return None
