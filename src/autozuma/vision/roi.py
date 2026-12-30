"""Game ROI extraction and alignment."""

from __future__ import annotations

import numpy as np

from autozuma.core.models import GameRoiResult, LevelRuntimeAssets, Point, RoiExtractionError
from autozuma.vision.image_io import match_background, native_background_confidence, to_gray
from autozuma.vision.space_level import SPACE_FRAME_HEIGHT, SPACE_FRAME_WIDTH, SPACE_LEVEL_ID


def extract_game_roi(frame_bgr: np.ndarray, level: LevelRuntimeAssets) -> GameRoiResult:
    """Locate and crop a supported level ROI within a raw BGR frame."""
    if level.background is None:
        if level.requires_special_detection and level.level_id == SPACE_LEVEL_ID:
            if frame_bgr.shape[:2] != (SPACE_FRAME_HEIGHT, SPACE_FRAME_WIDTH):
                raise RoiExtractionError(
                    "Dynamic space level requires an unscaled "
                    f"{SPACE_FRAME_WIDTH}x{SPACE_FRAME_HEIGHT} client frame."
                )
            return GameRoiResult(
                frame=frame_bgr.copy(),
                offset=Point(x=0.0, y=0.0),
                confidence=1.0,
            )
        raise RoiExtractionError(f"Level {level.level_id!r} has no static background.")

    background = level.background
    background_height, background_width = background.gray.shape[:2]
    frame_height, frame_width = frame_bgr.shape[:2]

    if frame_height < background_height or frame_width < background_width:
        raise RoiExtractionError(
            "Frame is smaller than the level background "
            f"({frame_width}x{frame_height} < {background_width}x{background_height})."
        )

    max_value, max_location = match_background(to_gray(frame_bgr), background.gray)
    max_value = native_background_confidence(frame_bgr, background.bgr, max_value)
    left, top = max_location
    roi = frame_bgr[top : top + background_height, left : left + background_width].copy()

    return GameRoiResult(
        frame=roi,
        offset=Point(x=float(left), y=float(top)),
        confidence=float(max_value),
    )
