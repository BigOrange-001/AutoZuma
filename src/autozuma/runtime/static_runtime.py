"""Pure single-frame runtime orchestration for static-background levels."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

import cv2
import numpy as np

from autozuma.core.models import CommandType, LauncherTemplateSet, LevelRuntimeAssets
from autozuma.decision.static_frame import (
    StatefulStaticFrameDecisionResult,
    decide_stateful_static_frame_from_world,
)
from autozuma.runtime.hud import PlayfieldEvidence, meter_full
from autozuma.runtime.modes import (
    RuntimeModeState,
    RuntimeModeUpdate,
    initial_runtime_mode_state,
    update_runtime_mode_state,
)
from autozuma.runtime.strategy_config import RuntimeStrategyConfig, build_runtime_strategy_config
from autozuma.strategy.action_updates import CommandOutcomeState
from autozuma.strategy.motion import exclude_bursts, exclude_projectiles
from autozuma.vision.clusters import build_topological_clusters
from autozuma.vision.coins import (
    CoinDetectionParams,
    CoinTrackerUpdate,
    CoinTrackingParams,
    update_active_coins_from_frame,
    update_coin_tracker_state,
)
from autozuma.vision.colors import UNKNOWN_COLOR
from autozuma.vision.launcher_stability import (
    LauncherColorStabilityParams,
    LauncherColorStabilityState,
    reset_launcher_color_stability,
    stabilize_launcher_colors,
)
from autozuma.vision.roi import extract_game_roi
from autozuma.vision.world_state import detect_static_world_state_from_roi


@dataclass(frozen=True)
class StaticRuntimeState:
    """Pure runtime state threaded through static-background frame decisions."""

    mode_state: RuntimeModeState
    command_outcome: CommandOutcomeState
    launcher_colors: LauncherColorStabilityState = field(
        default_factory=LauncherColorStabilityState
    )
    evidence: PlayfieldEvidence = field(default_factory=PlayfieldEvidence)


@dataclass(frozen=True)
class StaticRuntimeFrameParams:
    """Parameters for pure static runtime frame orchestration."""

    raw_values: Mapping[str, float]
    coin_detection: CoinDetectionParams = field(default_factory=CoinDetectionParams)
    coin_tracking: CoinTrackingParams = field(default_factory=CoinTrackingParams)
    launcher_colors: LauncherColorStabilityParams = field(
        default_factory=LauncherColorStabilityParams
    )


@dataclass(frozen=True)
class StaticRuntimeFrameResult:
    """Detailed pure runtime result for one static-background frame."""

    state: StaticRuntimeState
    decision: StatefulStaticFrameDecisionResult
    coin_update: CoinTrackerUpdate
    mode_update: RuntimeModeUpdate
    strategy_config: RuntimeStrategyConfig


def initial_static_runtime_state(current_time: float) -> StaticRuntimeState:
    """Return prototype-equivalent runtime state for a newly selected static level."""
    return StaticRuntimeState(
        mode_state=initial_runtime_mode_state(current_time),
        command_outcome=CommandOutcomeState(),
        launcher_colors=LauncherColorStabilityState(),
    )


def run_static_runtime_frame(
    *,
    frame_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    launcher_templates: LauncherTemplateSet,
    state: StaticRuntimeState,
    current_time: float,
    params: StaticRuntimeFrameParams,
) -> StaticRuntimeFrameResult:
    """Run one pure static-background runtime frame without capture or command execution."""
    roi_result = extract_game_roi(frame_bgr, level)
    coin_update = _update_active_coins(
        roi_frame_bgr=roi_result.frame,
        level=level,
        state=state.command_outcome,
        current_time=current_time,
        params=params,
    )

    command_state = replace(state.command_outcome, coin_tracker=coin_update.state)
    pre_config = build_runtime_strategy_config(
        values=params.raw_values,
        mode_state=state.mode_state,
        active_coins=coin_update.active_coins,
    )
    settings = pre_config.frame_decision
    # An observed swap may permit firing earlier than the nominal cooldown.
    # Otherwise only geometry and colors feed the next frame's motion estimate.
    tracking_only = (
        settings.speedrun
        and current_time < command_state.next_fire_ready_time
        and command_state.swap_expected is None
    )
    world_state = detect_static_world_state_from_roi(
        frame_roi_bgr=roi_result.frame,
        level=level,
        launcher_templates=launcher_templates,
        p_start_exclude=0.0 if settings.speedrun else settings.p_start_exclude,
        p_end_exclude=min(58.0, settings.p_end_exclude)
        if settings.speedrun
        else settings.p_end_exclude,
        **({"tracking_only": True} if tracking_only else {}),
    )
    if settings.speedrun and command_state.flights:
        observed = exclude_projectiles(
            world_state.entities,
            command_state.motion,
            level.topology.frog_pivot,
            command_state.flights,
            current_time,
        )
        if level.background is not None:
            # Dynamic space detection has already checked the full board.
            observed = exclude_bursts(
                roi_result.frame, observed, command_state.flights, level, current_time
            )
        if observed is not world_state.entities:
            world_state = replace(
                world_state,
                entities=observed,
                clusters=build_topological_clusters(observed, tracks=level.geometry.tracks),
            )
    if settings.speedrun and (
        roi_result.confidence < 0.22 or (world_state.launcher.confidence or 0.0) < 0.78
    ):
        world_state = replace(
            world_state,
            launcher=replace(
                world_state.launcher, current_ball=UNKNOWN_COLOR, next_ball=UNKNOWN_COLOR
            ),
        )
    stability = params.launcher_colors
    if (
        settings.speedrun
        and world_state.launcher.current_ball != UNKNOWN_COLOR
        and (world_state.launcher.confidence or 0.0) >= 0.84
    ):
        # The back gem is often visible for just one frame before firing.
        # A swap still requires observing the newly loaded ball before shooting.
        stability = LauncherColorStabilityParams(confirmation_frames=1)
    launcher_update = stabilize_launcher_colors(
        launcher=world_state.launcher,
        state=state.launcher_colors,
        params=stability,
    )
    world_state = replace(world_state, launcher=launcher_update.launcher)
    mode_update = update_runtime_mode_state(
        previous=state.mode_state,
        world_state=world_state,
        level=level,
        current_time=current_time,
        params=pre_config.mode_params,
    )
    evidence = state.evidence
    if settings.speedrun:
        evidence, full, danger = evidence.update(
            now=current_time,
            full=meter_full(roi_result.frame),
            danger=mode_update.state.is_rescue_mode,
        )
        mode_update = replace(
            mode_update,
            state=replace(
                mode_update.state,
                is_endgame_mode=mode_update.state.is_endgame_mode if full is None else full,
                is_rescue_mode=danger,
            ),
        )
        # Spawn evidence may be outside the shootable area. Keep it for mode detection.
        arcs = {track.track_id: track.cumulative_distances for track in level.geometry.tracks}
        shootable = tuple(
            ball
            for ball in world_state.entities
            if settings.p_start_exclude
            <= arcs[ball.track_id][ball.track_idx]
            <= arcs[ball.track_id][-1] - settings.p_end_exclude
            and 1 <= ball.x < 639
            and 1 <= ball.y < 479
        )
        if len(shootable) != len(world_state.entities):
            world_state = replace(
                world_state,
                entities=shootable,
                clusters=build_topological_clusters(shootable, tracks=level.geometry.tracks),
            )
    strategy_config = pre_config
    if (state.mode_state.is_endgame_mode, state.mode_state.is_rescue_mode) != (
        mode_update.state.is_endgame_mode,
        mode_update.state.is_rescue_mode,
    ):
        strategy_config = build_runtime_strategy_config(
            values=params.raw_values,
            mode_state=mode_update.state,
            active_coins=coin_update.active_coins,
        )
    decision = decide_stateful_static_frame_from_world(
        roi_result=roi_result,
        world_state=world_state,
        level=level,
        state=command_state,
        current_time=current_time,
        params=strategy_config.stateful_decision,
    )
    launcher_colors = launcher_update.state
    command_type = decision.decision.screen_command.command_type
    if _command_fires(command_type) or command_type is CommandType.SWAP:
        launcher_colors = reset_launcher_color_stability()

    return StaticRuntimeFrameResult(
        state=StaticRuntimeState(
            mode_state=mode_update.state,
            command_outcome=decision.state,
            launcher_colors=launcher_colors,
            evidence=evidence,
        ),
        decision=decision,
        coin_update=coin_update,
        mode_update=mode_update,
        strategy_config=strategy_config,
    )


def _update_active_coins(
    *,
    roi_frame_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    state: CommandOutcomeState,
    current_time: float,
    params: StaticRuntimeFrameParams,
) -> CoinTrackerUpdate:
    if level.background is None or not level.topology.treasure_points:
        return update_coin_tracker_state(
            state=state.coin_tracker,
            presences=(),
            treasure_points=level.topology.treasure_points,
            current_time=current_time,
            params=params.coin_tracking,
        )

    speedrun = bool(params.raw_values.get("speedrun"))
    tracking = params.coin_tracking
    if speedrun:
        # Long-lived coins stay visible for about 9.7 s. Leave enough
        # time for a shot across the board, and keep custom lifetimes.
        tracking = replace(
            tracking,
            min_active_lifetime=min(tracking.min_active_lifetime, 0.18),
            max_active_lifetime=9.0
            if tracking.max_active_lifetime == CoinTrackingParams.max_active_lifetime
            else tracking.max_active_lifetime,
            stale_timeout=min(tracking.stale_timeout, 0.19),
        )
    return update_active_coins_from_frame(
        frame_gray=cv2.cvtColor(roi_frame_bgr, cv2.COLOR_BGR2GRAY),
        background_gray=level.background.gray,
        treasure_points=level.topology.treasure_points,
        state=state.coin_tracker,
        current_time=current_time,
        detection_params=params.coin_detection,
        tracking_params=tracking,
        verify_gold_bgr=roi_frame_bgr if speedrun else None,
    )


def _command_fires(command_type: CommandType) -> bool:
    return command_type in {
        CommandType.SHOOT,
        CommandType.DOUBLE_SHOOT,
        CommandType.SWAP_SHOOT,
        CommandType.SWAP_DOUBLE_SHOOT,
    }
