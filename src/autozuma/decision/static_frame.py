"""Pure single-frame decision pipeline for static-background levels."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np

from autozuma.control.commands import map_command_to_screen
from autozuma.core.models import (
    Command,
    CommandType,
    GameRoiResult,
    LauncherTemplateSet,
    LevelRuntimeAssets,
    Point,
    TargetCandidate,
    WorldState,
)
from autozuma.strategy.action_updates import (
    CommandOutcomeParams,
    CommandOutcomeState,
    apply_command_outcome,
)
from autozuma.strategy.actions import apply_virtual_balls_to_clusters
from autozuma.strategy.coins import CoinScoringParams, score_coin_targets_for_color
from autozuma.strategy.commands import command_for_selected_target
from autozuma.strategy.discard import DISCARD_TARGET, DiscardParams, discard_target
from autozuma.strategy.motion import TrackMotion, observe_motion
from autozuma.strategy.opening import PendingShot
from autozuma.strategy.selection import TargetSelectionParams, select_best_clear_target
from autozuma.strategy.speedrun import Opportunities, evaluate_shots
from autozuma.strategy.swap import SwapDecision, SwapDecisionParams, choose_swap_candidates
from autozuma.strategy.targets import (
    PAIR_TARGET,
    TargetScoringParams,
    score_basic_targets,
    score_basic_targets_for_color,
)
from autozuma.vision.colors import UNKNOWN_COLOR
from autozuma.vision.roi import extract_game_roi
from autozuma.vision.world_state import detect_static_world_state_from_roi


@dataclass(frozen=True)
class StaticFrameDecisionParams:
    """Parameters for a pure static-frame decision pass."""

    target_scoring: TargetScoringParams = field(default_factory=TargetScoringParams)
    target_swap: SwapDecisionParams = field(default_factory=SwapDecisionParams)
    target_selection: TargetSelectionParams = field(default_factory=TargetSelectionParams)
    coin_scoring: CoinScoringParams = field(default_factory=CoinScoringParams)
    active_coins: tuple[Point, ...] = ()
    fallback_discard: DiscardParams = field(default_factory=DiscardParams)
    p_start_exclude: float = 0.0
    p_end_exclude: float = 0.0
    speedrun: bool = False
    endgame: bool = False
    rescue: bool = False


@dataclass(frozen=True)
class StaticFrameDecisionResult:
    """Detailed result for one pure static-frame decision pass."""

    roi_result: GameRoiResult
    world_state: WorldState
    current_candidates: tuple[TargetCandidate, ...]
    next_candidates: tuple[TargetCandidate, ...]
    swap_decision: SwapDecision
    aim_candidates: tuple[TargetCandidate, ...]
    selected_target: TargetCandidate | None
    roi_command: Command
    screen_command: Command
    used_fallback: bool = False


@dataclass(frozen=True)
class StatefulStaticFrameDecisionParams:
    """Parameters for pure stateful static-frame decision planning."""

    frame_decision: StaticFrameDecisionParams = field(default_factory=StaticFrameDecisionParams)
    outcome: CommandOutcomeParams = field(default_factory=CommandOutcomeParams)
    swap_cooldown: float = 0.5


@dataclass(frozen=True)
class StatefulStaticFrameDecisionResult:
    """Pure frame decision plus updated runtime-planning state."""

    decision: StaticFrameDecisionResult
    state: CommandOutcomeState
    can_fire: bool
    can_swap: bool


def decide_static_frame_command(
    frame_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    launcher_templates: LauncherTemplateSet,
    params: StaticFrameDecisionParams = StaticFrameDecisionParams(),
) -> Command:
    """Return a screen-frame command for one static-background game frame."""
    return decide_static_frame(
        frame_bgr=frame_bgr,
        level=level,
        launcher_templates=launcher_templates,
        params=params,
    ).screen_command


def decide_static_frame(
    frame_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    launcher_templates: LauncherTemplateSet,
    params: StaticFrameDecisionParams = StaticFrameDecisionParams(),
    allow_swap: bool = True,
) -> StaticFrameDecisionResult:
    """Return detailed pure decision data for one static-background game frame."""
    roi_result = extract_game_roi(frame_bgr, level)
    world_state = detect_static_world_state_from_roi(
        frame_roi_bgr=roi_result.frame,
        level=level,
        launcher_templates=launcher_templates,
        p_start_exclude=params.p_start_exclude,
        p_end_exclude=params.p_end_exclude,
    )
    return decide_static_frame_from_world(
        roi_result=roi_result,
        world_state=world_state,
        level=level,
        params=params,
        allow_swap=allow_swap,
    )


def decide_stateful_static_frame(
    frame_bgr: np.ndarray,
    level: LevelRuntimeAssets,
    launcher_templates: LauncherTemplateSet,
    state: CommandOutcomeState,
    current_time: float,
    params: StatefulStaticFrameDecisionParams = StatefulStaticFrameDecisionParams(),
) -> StatefulStaticFrameDecisionResult:
    """Return a pure static-frame decision and updated runtime-planning state."""
    frame_params = _params_with_action_state(
        params.frame_decision,
        state=state,
        current_time=current_time,
    )
    roi_result = extract_game_roi(frame_bgr, level)
    world_state = detect_static_world_state_from_roi(
        frame_roi_bgr=roi_result.frame,
        level=level,
        launcher_templates=launcher_templates,
        p_start_exclude=frame_params.p_start_exclude,
        p_end_exclude=frame_params.p_end_exclude,
    )
    return decide_stateful_static_frame_from_world(
        roi_result=roi_result,
        world_state=world_state,
        level=level,
        state=state,
        current_time=current_time,
        params=params,
    )


def decide_stateful_static_frame_from_world(
    roi_result: GameRoiResult,
    world_state: WorldState,
    level: LevelRuntimeAssets,
    state: CommandOutcomeState,
    current_time: float,
    params: StatefulStaticFrameDecisionParams = StatefulStaticFrameDecisionParams(),
) -> StatefulStaticFrameDecisionResult:
    """Return a stateful pure decision from an already-extracted ROI/world state."""
    frame_params = _params_with_action_state(
        params.frame_decision,
        state=state,
        current_time=current_time,
    )
    can_swap = current_time - state.last_swap_time >= params.swap_cooldown
    can_fire = current_time >= state.next_fire_ready_time
    outcome_params = params.outcome
    if frame_params.speedrun:
        # The current ball is rendered before the launcher is able to fire.
        # A visible back gem confirms the shorter, six-frame reload.
        if (
            world_state.launcher.next_ball == UNKNOWN_COLOR
            and state.last_fire_time > 0
            and current_time - state.last_fire_time < 0.22
        ):
            can_fire = False
        if state.swap_expected and state.swap_expected != UNKNOWN_COLOR:
            elapsed = current_time - state.last_swap_time
            if world_state.launcher.current_ball != state.swap_expected:
                # A queued swap may not yet have taken effect. Do not assume
                # it succeeded, or keep waiting indefinitely if it was lost.
                can_fire = can_fire and elapsed >= 0.10
            elif (
                0.025 <= elapsed < 0.055
                and (world_state.launcher.confidence or 0.0) >= 0.84
                and state.next_fire_ready_time <= state.last_swap_time + 0.055
                and current_time >= state.last_fire_time + outcome_params.fire_cooldown
            ):
                can_fire = True
        state = replace(
            state,
            motion=observe_motion(state.motion, level, world_state.entities, current_time),
            pending_shot=state.pending_shot.observe(world_state, current_time)
            if state.pending_shot
            else None,
        )
        # Use the same observed speed for the intercept, the in-flight
        # marble and the interval during which that target stays reserved.
        multiplier = 2.5 if world_state.launcher.accuracy_beam else 1.0
        outcome_params = replace(
            params.outcome, speedrun=True, bullet_speed=params.outcome.bullet_speed * multiplier
        )
    else:
        clusters = apply_virtual_balls_to_clusters(
            clusters=world_state.clusters,
            state=state.action_tracker,
            current_time=current_time,
        )
        if clusters != world_state.clusters:
            world_state = replace(world_state, clusters=clusters)

    decision = decide_static_frame_from_world(
        roi_result=roi_result,
        world_state=world_state,
        level=level,
        params=frame_params,
        allow_swap=can_swap,
        motion=state.motion,
        pending_shot=state.pending_shot,
        bullet_speed=outcome_params.bullet_speed,
        reloading=frame_params.speedrun and not can_fire,
    )
    if (
        frame_params.speedrun
        and decision.selected_target is not None
        and decision.selected_target.target_type in {PAIR_TARGET, DISCARD_TARGET}
        and world_state.launcher.next_ball == UNKNOWN_COLOR
        and state.last_fire_time > 0
        and current_time - state.last_fire_time < 0.26
    ):
        # Give the next gem at most two more frames to reveal a clear.
        can_fire = False
    if not can_fire and decision.screen_command.command_type != CommandType.NO_OP:
        decision = replace(
            decision,
            roi_command=Command(command_type=CommandType.NO_OP),
            screen_command=Command(command_type=CommandType.NO_OP),
        )
    updated_state = apply_command_outcome(
        state=state,
        command=decision.roi_command,
        selected_target=decision.selected_target if can_fire else None,
        world_state=decision.world_state,
        level=level,
        current_time=current_time,
        params=outcome_params,
    )

    return StatefulStaticFrameDecisionResult(
        decision=decision,
        state=updated_state,
        can_fire=can_fire,
        can_swap=can_swap,
    )


def decide_static_frame_from_world(
    roi_result: GameRoiResult,
    world_state: WorldState,
    level: LevelRuntimeAssets,
    params: StaticFrameDecisionParams = StaticFrameDecisionParams(),
    allow_swap: bool = True,
    *,
    motion: TrackMotion | None = None,
    pending_shot: PendingShot | None = None,
    bullet_speed: float = 800.0,
    reloading: bool = False,
) -> StaticFrameDecisionResult:
    """Compare the best *playable* shot for each color before choosing a swap."""
    bounds = (roi_result.frame.shape[1], roi_result.frame.shape[0])
    if reloading:
        shots = Opportunities()
    elif params.speedrun:
        shots = evaluate_shots(
            world=world_state,
            level=level,
            bounds=bounds,
            scoring=params.target_scoring,
            coins=params.active_coins,
            coin_params=params.coin_scoring,
            discard_params=params.fallback_discard,
            motion=motion,
            pending_shot=pending_shot,
            bullet_speed=bullet_speed,
            rescue=params.rescue,
            endgame=params.endgame,
        )
    else:
        shots = _classic_shots(world_state, level, params)
    if allow_swap:
        swap_decision = choose_swap_candidates(
            current_candidates=shots.current,
            next_candidates=shots.following,
            current_color=world_state.launcher.current_ball,
            next_color=world_state.launcher.next_ball,
            params=params.target_swap,
        )
    else:
        swap_decision = _stay_for_swap_cooldown(shots.current, shots.following)
    aim_candidates = tuple(swap_decision.candidates)
    selected_target = aim_candidates[0] if aim_candidates else None
    used_fallback = selected_target is None and not reloading
    if used_fallback:
        if params.speedrun:
            # Never discard the swapped ball before its new color stabilizes.
            selected_target = shots.discard if allow_swap else None
        else:
            selected_target = discard_target(
                world_state=world_state,
                level=level,
                roi_size=bounds,
                params=params.fallback_discard,
            )
    swap = swap_decision.should_swap and not used_fallback
    if params.speedrun and swap:
        # The new color and the target must both be observed again after
        # swapping. Actuation of the projectile belongs to a later frame.
        roi_command = Command(command_type=CommandType.SWAP)
    else:
        roi_command = command_for_selected_target(selected_target, swap=swap)
    return StaticFrameDecisionResult(
        roi_result=roi_result,
        world_state=world_state,
        current_candidates=shots.current,
        next_candidates=shots.following,
        swap_decision=swap_decision,
        aim_candidates=aim_candidates,
        selected_target=selected_target,
        roi_command=roi_command,
        screen_command=map_command_to_screen(roi_command, roi_result),
        used_fallback=used_fallback and selected_target is not None,
    )


def _classic_shots(
    world_state: WorldState, level: LevelRuntimeAssets, params: StaticFrameDecisionParams
) -> Opportunities:
    candidates = score_basic_targets(
        world_state=world_state,
        level=level,
        params=params.target_scoring,
    ) + score_coin_targets_for_color(
        world_state=world_state,
        level=level,
        active_coins=params.active_coins,
        target_color=world_state.launcher.current_ball,
        params=params.coin_scoring,
    )
    next_candidates = score_basic_targets_for_color(
        world_state=world_state,
        level=level,
        target_color=world_state.launcher.next_ball,
        params=params.target_scoring,
    ) + score_coin_targets_for_color(
        world_state=world_state,
        level=level,
        active_coins=params.active_coins,
        target_color=world_state.launcher.next_ball,
        params=params.coin_scoring,
    )

    def playable(items: tuple[TargetCandidate, ...]) -> tuple[TargetCandidate, ...]:
        best = select_best_clear_target(
            world_state=world_state,
            candidates=items,
            frog_pivot=level.topology.frog_pivot,
            params=params.target_selection,
        )
        if best is None:
            return ()
        return (best,) + tuple(
            item for item in items if item is not best and item.score <= best.score
        )

    return Opportunities(playable(candidates), playable(next_candidates) if next_candidates else ())


def _params_with_action_state(
    params: StaticFrameDecisionParams,
    state: CommandOutcomeState,
    current_time: float,
) -> StaticFrameDecisionParams:
    target_scoring = replace(
        params.target_scoring,
        action_state=state.action_tracker,
        current_time=current_time,
    )
    return replace(params, target_scoring=target_scoring)


def _stay_for_swap_cooldown(
    candidates: tuple[TargetCandidate, ...],
    next_candidates: tuple[TargetCandidate, ...],
) -> SwapDecision:
    return SwapDecision(
        should_swap=False,
        candidates=candidates,
        current_best_score=_best_positive_score(candidates),
        next_best_score=_best_positive_score(next_candidates),
        reason="swap cooldown active",
    )


def _best_positive_score(candidates: tuple[TargetCandidate, ...]) -> float:
    if not candidates:
        return 0.0
    return max(0.0, max(candidate.score for candidate in candidates))
