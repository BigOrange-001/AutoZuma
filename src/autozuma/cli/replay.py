"""Measure perception and decisions on a local game recording, without any input driver."""

from __future__ import annotations

import argparse
import json
import math
import time
from collections import Counter
from pathlib import Path
from typing import cast

import cv2
import numpy as np

from autozuma.control.execution import ExecutionDriver
from autozuma.runtime.config import load_runtime_values
from autozuma.runtime.grade import GradeCaptureParams
from autozuma.runtime.host import StaticHostFrameParams
from autozuma.runtime.live import build_live_static_session_context
from autozuma.runtime.menu import AdventureMenuParams
from autozuma.runtime.metrics import FrameMetrics
from autozuma.runtime.session import (
    StaticSessionParams,
    StaticSessionState,
    run_static_session_frame,
)
from autozuma.runtime.static_runtime import StaticRuntimeFrameParams
from autozuma.runtime.ui import UiAutomationParams


def client_frame(frame: np.ndarray, crop: tuple[int, int, int, int] | None) -> np.ndarray:
    """Normalize an explicitly selected game area to the 640×480 client."""
    if crop is None:
        if frame.shape[:2] != (480, 640):
            raise ValueError("Select the game client with --crop X Y WIDTH HEIGHT")
        return frame
    x, y, width, height = crop
    if (
        min(x, y) < 0
        or min(width, height) <= 0
        or (x + width > frame.shape[1] or y + height > frame.shape[0])
    ):
        raise ValueError("Client rectangle outside the recording")
    return cv2.resize(frame[y : y + height, x : x + width], (640, 480))


def replay(
    video: Path,
    crop: tuple[int, int, int, int] | None = None,
    config: Path | None = None,
    limit: int | None = None,
) -> dict[str, object]:
    if not video.is_file():
        raise FileNotFoundError(video)
    if limit is not None and limit <= 0:
        raise ValueError("Frame limit must be positive")
    cv2.setNumThreads(1)
    ctx = build_live_static_session_context()
    session = StaticSessionState()
    params = StaticSessionParams(
        host=StaticHostFrameParams(
            StaticRuntimeFrameParams(load_runtime_values(config)), execute_commands=False
        ),
        ui=UiAutomationParams(poll_interval=math.inf),
        grade=GradeCaptureParams(enabled=False),
        menu=AdventureMenuParams(poll_interval=math.inf),
    )
    counts = Counter()
    commands = Counter()
    metrics = FrameMetrics()
    known = 0
    total = 0
    capture = cv2.VideoCapture(str(video))
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        if not capture.isOpened() or not math.isfinite(fps) or fps <= 0:
            raise ValueError("Cannot read frame rate from video")
        begin = time.perf_counter()
        while limit is None or total < limit:
            ok, source = capture.read()
            if not ok:
                break
            frame = client_frame(source, crop)
            started = time.perf_counter()
            result = run_static_session_frame(
                frame_bgr=frame,
                registry=ctx.registry,
                launcher_templates=ctx.launcher_templates,
                state=session,
                current_time=1.0 + total / fps,
                params=params,
                driver=cast(ExecutionDriver, None),
            )
            cost = 1000 * (time.perf_counter() - started)
            session = result.state
            total += 1
            metrics.observe(started, cost, playing=result.host_result is not None)
            if result.host_result is not None:
                counts[session.level_id] += 1
                decision = result.host_result.runtime.decision.decision
                known += int(decision.world_state.launcher.current_ball != "unknown")
                commands[decision.screen_command.command_type.value] += 1
        elapsed = time.perf_counter() - begin
    finally:
        capture.release()
    if not total:
        raise ValueError("The recording contained no readable frames")
    timings = metrics.summary(30)
    timings.pop("fps", None)
    return {
        "decoded_frames": total,
        "recording_fps": round(fps, 3),
        "offline_fps_including_decode": round(total / elapsed, 2),
        "gameplay_ms_excluding_decode": timings,
        "maps": dict(counts),
        "loaded_ball_frames": known,
        "hypothetical_commands": dict(commands),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--crop", type=int, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    result = replay(args.video, args.crop, args.config, args.limit)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
