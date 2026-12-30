"""Runtime controller used by the GUI shell."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event
from time import time

import numpy as np

from autozuma.project_paths import project_path
from autozuma.runtime.debug import (
    DebugOutputResult,
    FileDebugOutputSink,
    render_static_session_overlay,
)
from autozuma.runtime.host import StaticHostFrameParams
from autozuma.runtime.live import (
    LiveStaticSessionContext,
    LiveStaticSessionParams,
    build_live_static_session_context,
    run_live_static_session_frame,
)
from autozuma.runtime.loop import LiveLoopState, initial_live_loop_state
from autozuma.runtime.menu import AdventureMenuParams
from autozuma.runtime.session import StaticSessionParams
from autozuma.runtime.static_runtime import StaticRuntimeFrameParams
from autozuma.runtime.ui import UiAutomationParams

DEBUG_SNAPSHOT_INTERVAL_SECONDS = 10.0


@dataclass(frozen=True)
class GuiRuntimeSettings:
    """Settings supplied by the GUI for live control."""

    raw_values: Mapping[str, float]
    window_title: str = "zuma deluxe"
    fps: float = 30.0
    map_redetect_interval: float = 4.0
    level_min_confidence: float = 0.25
    debug_dir: Path = field(default_factory=lambda: project_path("debug"))


@dataclass(frozen=True)
class GuiRuntimeStep:
    """Summary of one GUI-triggered runtime step."""

    state: LiveLoopState
    level_id: str | None
    command_type: str
    message: str
    commands_enabled: bool = False
    mouse_mode: str = "virtual"
    mode: str | None = None
    preview_bgr: np.ndarray | None = None
    debug_snapshots_enabled: bool = False
    debug_snapshot_saved: bool = False


class GuiRuntimeController:
    """Small bridge from GUI controls to the existing live static adapter."""

    def __init__(
        self,
        *,
        context_factory: Callable[[], LiveStaticSessionContext] = build_live_static_session_context,
        frame_runner: Callable[..., object] = run_live_static_session_frame,
        clock: Callable[[], float] = time,
    ) -> None:
        self._context_factory = context_factory
        self._frame_runner = frame_runner
        self._clock = clock
        self._context: LiveStaticSessionContext | None = None
        self.state = initial_live_loop_state()
        self.is_armed = False
        self.debug_snapshots_enabled = False
        self._last_debug_snapshot_time = 0.0
        self._next_preview_time = 0.0
        self._cancelled = Event()

    def arm(self) -> None:
        """Arm frame processing and reset session detection state."""
        self._cancelled.set()
        self._cancelled = Event()
        self.is_armed = True
        self._next_preview_time = 0.0
        self.state = replace(initial_live_loop_state(), hotkeys=self.state.hotkeys)

    def safe(self) -> None:
        """Stop GUI-triggered frame processing."""
        self._cancelled.set()
        self.is_armed = False

    def toggle_debug_snapshots(self) -> bool:
        """Toggle periodic debug snapshot output."""
        self.debug_snapshots_enabled = not self.debug_snapshots_enabled
        if self.debug_snapshots_enabled:
            self._last_debug_snapshot_time = self._clock()
        return self.debug_snapshots_enabled

    def step(
        self,
        settings: GuiRuntimeSettings,
    ) -> GuiRuntimeStep:
        """Run one live frame when armed."""
        cancelled = self._cancelled
        if not self.is_armed:
            return GuiRuntimeStep(
                state=self.state,
                level_id=self.state.session.level_id,
                command_type="NO_OP",
                message="safe",
                debug_snapshots_enabled=self.debug_snapshots_enabled,
            )

        if self._context is None:
            self._context = self._context_factory()
        if cancelled.is_set():
            raise InterruptedError("Previous session stopped")

        current_time = self._clock()
        should_save_debug = (
            self.debug_snapshots_enabled
            and current_time - self._last_debug_snapshot_time >= DEBUG_SNAPSHOT_INTERVAL_SECONDS
        )
        preview_sink = _GuiPreviewSink(
            file_sink=FileDebugOutputSink(settings.debug_dir) if should_save_debug else None,
            render=current_time >= self._next_preview_time,
        )
        commands_enabled = self.is_armed
        result = self._frame_runner(
            context=self._context,
            state=self.state.session,
            current_time=current_time,
            params=replace(
                _live_params(settings, execute_commands=commands_enabled), cancelled=cancelled
            ),
            debug_output=preview_sink,
        )
        if cancelled.is_set():
            raise InterruptedError("Previous session stopped")
        if preview_sink.preview_bgr is not None:
            self._next_preview_time = current_time + 0.09
        if preview_sink.debug_output_result is not None:
            self._last_debug_snapshot_time = current_time
        self.state = LiveLoopState(session=result.state, hotkeys=self.state.hotkeys)
        command_type = _command_type_from_result(result)
        return GuiRuntimeStep(
            state=self.state,
            level_id=result.state.level_id,
            command_type=command_type,
            message=_result_message(
                result,
                debug_saved=preview_sink.debug_output_result is not None,
            ),
            commands_enabled=commands_enabled,
            mouse_mode="virtual"
            if bool(settings.raw_values.get("virtual_mouse", 1.0))
            else "physical",
            mode=_mode_from_result(result),
            preview_bgr=preview_sink.preview_bgr,
            debug_snapshots_enabled=self.debug_snapshots_enabled,
            debug_snapshot_saved=preview_sink.debug_output_result is not None,
        )


def _live_params(
    settings: GuiRuntimeSettings,
    *,
    execute_commands: bool,
) -> LiveStaticSessionParams:
    return LiveStaticSessionParams(
        session=StaticSessionParams(
            host=StaticHostFrameParams(
                runtime=StaticRuntimeFrameParams(raw_values=settings.raw_values),
                execute_commands=execute_commands,
            ),
            level_min_confidence=settings.level_min_confidence,
            map_redetect_interval=settings.map_redetect_interval,
            ui=UiAutomationParams(poll_interval=0.2, click_burst_count=1),
            menu=AdventureMenuParams(from_title=True),
        ),
        window_title=settings.window_title,
        use_virtual_mouse=bool(settings.raw_values.get("virtual_mouse", 1.0)),
        window_only=bool(settings.raw_values.get("virtual_mouse", 1.0)),
    )


def _command_type_from_result(result: object) -> str:
    host_result = getattr(result, "host_result", None)
    if host_result is not None:
        return host_result.runtime.decision.decision.screen_command.command_type.value

    ui_result = getattr(result, "ui_result", None)
    if ui_result is not None:
        return ui_result.automation.command.command_type.value

    return "NO_OP"


def _mode_from_result(result: object) -> str | None:
    host_result = getattr(result, "host_result", None)
    if host_result is None:
        state = getattr(result, "state", None)
        phase = getattr(state, "phase", None)
        return getattr(phase, "value", None)

    mode_update = getattr(host_result.runtime, "mode_update", None)
    mode_state = getattr(mode_update, "state", None)
    mode = getattr(mode_state, "mode", None)
    return getattr(mode, "value", None)


def _result_message(result: object, *, debug_saved: bool) -> str:
    ui_result = getattr(result, "ui_result", None)
    grade_capture = getattr(ui_result, "grade_capture", None)
    game_over_capture = getattr(ui_result, "game_over_capture", None)
    menu_result = getattr(ui_result, "menu", None)
    status = getattr(getattr(grade_capture, "status", None), "value", None)
    if status == "recorded":
        stats = getattr(grade_capture, "stats", None)
        return f"grade recorded: {getattr(stats, 'grade', 'unknown')}"
    if status == "retryable_failure":
        return f"grade OCR retry: {getattr(grade_capture, 'error', 'unknown error')}"
    game_over_status = getattr(getattr(game_over_capture, "status", None), "value", None)
    if game_over_status == "recorded":
        stats = getattr(game_over_capture, "stats", None)
        return (
            f"game over recorded: {getattr(stats, 'grade', 'unknown')} "
            f"score={getattr(stats, 'total_score', 'unknown')}"
        )
    if game_over_status == "retryable_failure":
        return f"game over OCR retry: {getattr(game_over_capture, 'error', 'unknown error')}"
    if getattr(menu_result, "detected", False):
        return "adventure menu: doorway click"
    return "frame+debug" if debug_saved else "frame"


class _GuiPreviewSink:
    def __init__(
        self, file_sink: FileDebugOutputSink | None = None, *, render: bool = True
    ) -> None:
        self._file_sink = file_sink
        self._render = render
        self.preview_bgr: np.ndarray | None = None
        self.debug_output_result: DebugOutputResult | None = None

    def write(
        self,
        *,
        frame_bgr: np.ndarray,
        session_result: object,
        current_time: float,
    ) -> DebugOutputResult | None:
        if self._render:
            self.preview_bgr = render_static_session_overlay(frame_bgr, session_result)
        if self._file_sink is None:
            return None
        self.debug_output_result = self._file_sink.write(
            frame_bgr=frame_bgr,
            session_result=session_result,
            current_time=current_time,
        )
        return self.debug_output_result
