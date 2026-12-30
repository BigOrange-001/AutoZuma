"""Run a bounded, window-only Adventure attempt and preserve visual evidence."""

from __future__ import annotations

import argparse
import csv
import json
import math
import time
from dataclasses import asdict
from pathlib import Path

import cv2

from autozuma.control.background import BackgroundWindow
from autozuma.control.win32_executor import find_game_window
from autozuma.project_paths import project_path
from autozuma.runtime.campaign import summarize_attempt
from autozuma.runtime.config import load_runtime_values
from autozuma.runtime.grade import GradeCaptureParams, GradeCaptureStatus
from autozuma.runtime.host import StaticHostFrameParams
from autozuma.runtime.hud import LifeTracker, playfield_visible, read_lives
from autozuma.runtime.live import build_live_static_session_context
from autozuma.runtime.menu import AdventureMenuParams
from autozuma.runtime.metrics import FrameMetrics
from autozuma.runtime.session import (
    StaticSessionParams,
    StaticSessionState,
    run_static_session_frame,
)
from autozuma.runtime.static_runtime import StaticRuntimeFrameParams
from autozuma.runtime.ui import UiAutomationParams, detect_ui_button
from autozuma.vision.image_io import write_bgr_image


def _next_frame(nominal: float, started: float, period: float) -> tuple[float, float]:
    """Keep phase through short delays, without bursts of back-to-back captures."""
    if started - nominal > 4 * period:
        # Drop a long stall (for example, a result dialog or a level load).
        nominal = started
    nominal += period
    return nominal, max(nominal, started + 0.65 * period)


def run_attempt(
    channel: BackgroundWindow,
    output: Path,
    *,
    seconds: float,
    fps: float = 30,
    from_title: bool = False,
    resume: bool = False,
    samples: bool = False,
    config: Path | None = None,
) -> None:
    """Only attach to an already running game. Never launch it or edit saves."""
    if not math.isfinite(seconds) or seconds <= 0 or not 1 <= fps <= 120:
        raise ValueError("Expected positive duration and 1–120 fps")
    cv2.setNumThreads(1)
    ctx = build_live_static_session_context()
    values = load_runtime_values(config)
    output.mkdir(parents=True, exist_ok=False)
    (output / "settings.json").write_text(json.dumps(values, indent=2), encoding="utf-8")
    params = StaticSessionParams(
        host=StaticHostFrameParams(StaticRuntimeFrameParams(values), swap_delay_ms=55),
        ui=UiAutomationParams(poll_interval=0.19, click_burst_count=1),
        menu=AdventureMenuParams(from_title=from_title or resume, resume=resume),
        grade=GradeCaptureParams(root=output / "results"),
    )
    state = StaticSessionState()
    metrics = FrameMetrics()
    lives = LifeTracker()
    last_level = None
    last_reading = None
    doorway = None
    final_at = None
    continued = False
    longest_gap = 0.0
    readings = 0
    seq = 0
    begin = nominal = due = last_play = time.perf_counter()
    next_status = next_hud = next_sample = begin
    with (
        (output / "frames.csv").open("w", newline="", encoding="utf-8") as stream,
        (output / "events.jsonl").open("w", encoding="utf-8", buffering=1) as events,
    ):
        writer = csv.writer(stream)
        writer.writerow(
            (
                "seconds",
                "cost_ms",
                "capture_ms",
                "map",
                "balls",
                "current",
                "next",
                "confidence",
                "mode",
                "command",
                "target",
                "x",
                "y",
                "reason",
            )
        )

        def record(event: str, **data: object) -> None:
            elapsed = round(time.perf_counter() - begin, 2)
            line = json.dumps({"seconds": elapsed, "event": event, **data})
            print(line, file=events)
            print(line, flush=True)

        record("start", resume=resume)
        while not (output / "STOP").exists():
            delay = due - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            started = time.perf_counter()
            elapsed = started - begin
            if final_at is not None and (elapsed >= seconds or started - final_at >= 82):
                break
            if elapsed >= seconds or (final_at is None and started - last_play > 55):
                record("timeout", idle=round(started - last_play, 2))
                break
            nominal, due = _next_frame(nominal, started, 1 / fps)
            frame = channel.capture()
            captured = time.perf_counter()
            if final_at is not None:
                # The in-game total may appear after the individual result.
                # Advance only the final story's Continue prompt. No more
                # gameplay, item selection or name entry is permitted here.
                if not continued and started - final_at > 6:
                    button = detect_ui_button(frame, ctx.registry.templates.ui, min_confidence=0.92)
                    if (
                        button
                        and button.template_id == "continue"
                        and abs(button.target.x - 514) <= 3
                        and abs(button.target.y - 419) <= 3
                    ):
                        channel.ui_click(button.target)
                        if channel.last_ui_press is not None:
                            continued = True
                            record("ending_continue")
                write_bgr_image(output / f"ending{int(elapsed * 1000):08d}.png", frame)
                due = started + 0.5
                continue
            result = run_static_session_frame(
                frame_bgr=frame,
                registry=ctx.registry,
                launcher_templates=ctx.launcher_templates,
                state=state,
                current_time=time.time(),
                params=params,
                driver=channel,
            )
            cost = (time.perf_counter() - started) * 1000
            state = result.state
            seq += 1
            metrics.observe(started, cost, playing=result.host_result is not None)
            base = (round(elapsed, 4), round(cost, 2), round((captured - started) * 1000, 2))
            if result.level_changed:
                record("map", level=state.level_id)
            if state.level_id:
                last_level = state.level_id
            if result.host_result is not None:
                last_play = started
                runtime = result.host_result.runtime
                decision = runtime.decision.decision
                launcher = decision.world_state.launcher
                target = decision.selected_target
                command = decision.screen_command.command_type.value
                writer.writerow(
                    (
                        *base,
                        state.level_id,
                        len(decision.world_state.entities),
                        launcher.current_ball,
                        launcher.next_ball,
                        round(launcher.confidence or 0, 3),
                        runtime.state.mode_state.mode.value,
                        command,
                        target.target_type if target else "",
                        target.x if target else "",
                        target.y if target else "",
                        target.reason if target else "",
                    )
                )
            else:
                writer.writerow(base)
            if started >= next_hud and playfield_visible(frame):
                next_hud = started + 0.33
                count = read_lives(frame)
                if count is not None:
                    readings += 1
                    if last_reading is not None:
                        longest_gap = max(longest_gap, elapsed - last_reading)
                    last_reading = elapsed
                if lives.observe(count):
                    record("lives", count=count, losses=lives.losses, level=last_level)
                hud = output / "hud"
                hud.mkdir(exist_ok=True)
                write_bgr_image(hud / f"{int(elapsed * 1000):08d}.png", frame[:26, :375])
            if (samples or last_level == "space") and started >= next_sample:
                next_sample = started + (0.08 if last_level == "space" else 0.30)
                boards = output / "boards"
                boards.mkdir(exist_ok=True)
                write_bgr_image(
                    boards / f"{int(elapsed * 1000):08d}.jpg", frame, (cv2.IMWRITE_JPEG_QUALITY, 90)
                )
            if started >= next_status:
                next_status = started + 2
                stream.flush()
                write_bgr_image(output / "last.png", frame)
            ui = result.ui_result
            if ui is None:
                continue
            if ui.automation.command.primary_target:
                write_bgr_image(output / f"ui{seq:06d}.png", frame)
                if channel.last_ui_press is None:
                    record("menu_unresponsive")
            if ui.menu and ui.menu.command.primary_target and doorway is None:
                target = ui.menu.command.primary_target
                if (target.x, target.y) == (251, 335) and channel.last_ui_press is not None:
                    doorway = channel.last_ui_press - begin
                    record("first_door", pressed_at=round(doorway, 4))
            if ui.game_over_capture and ui.game_over_capture.stats:
                record("game_over", **asdict(ui.game_over_capture.stats))
                break
            grade = ui.grade_capture
            if grade and grade.status is GradeCaptureStatus.RECORDED and grade.stats:
                stats = grade.stats
                record("stats", level=last_level, **asdict(stats))
                if stats.grade == "13-1" and last_level == "space":
                    final_at = time.perf_counter()
            elif grade and grade.error:
                record("ocr_error", message=grade.error)
        record(
            "finish",
            ui_timeouts=channel.ui_timeouts,
            losses=lives.losses,
            life_readings=readings,
            longest_reading_gap=round(longest_gap, 2),
            **metrics.summary(fps),
        )
    summarize_attempt(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=7200)
    parser.add_argument("--fps", type=float, default=30)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--report", type=Path, help="Summarize an existing run without attaching")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--from-title", action="store_true")
    parser.add_argument("--resume", action="store_true", help="Allow continuing an existing save")
    parser.add_argument("--samples", action="store_true", help="Keep three board images per second")
    args = parser.parse_args()
    if args.report:
        print(json.dumps(summarize_attempt(args.report), indent=2))
        return
    output = args.output or project_path("debug", "ace", time.strftime("%Y%m%d-%H%M%S"))
    hwnd, _ = find_game_window()
    run_attempt(
        BackgroundWindow(hwnd),
        output,
        seconds=args.seconds,
        fps=args.fps,
        config=args.config,
        from_title=args.from_title,
        resume=args.resume,
        samples=args.samples,
    )


if __name__ == "__main__":
    main()
